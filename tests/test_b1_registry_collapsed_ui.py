"""Tests for B1-Frontend view switcher, L2 bundle summary counts, and drawer UI."""

from __future__ import annotations

from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.server import shell_pages  # noqa: E402


def _create_map_db(db_path: Path, *, with_link_bundles: bool) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE meta (
                schema_version TEXT NOT NULL,
                built_at TEXT NOT NULL,
                build_commit TEXT NOT NULL,
                paper_count INTEGER NOT NULL,
                claim_count INTEGER NOT NULL,
                node_count INTEGER NOT NULL,
                link_count INTEGER NOT NULL,
                edge_count INTEGER NOT NULL,
                single_claim_link_count INTEGER NOT NULL,
                method_performance_claim_count INTEGER NOT NULL,
                open_targets_row_count INTEGER NOT NULL,
                license TEXT NOT NULL
            );
            CREATE TABLE papers (
                paper_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                journal TEXT,
                year INTEGER,
                doi TEXT,
                pmid TEXT,
                pmcid TEXT,
                url TEXT,
                schema_version TEXT,
                access_status TEXT,
                license TEXT,
                retracted INTEGER NOT NULL,
                contributor_handle TEXT,
                entry_rel TEXT,
                claim_count INTEGER NOT NULL,
                added_at TEXT
            );
            CREATE TABLE nodes (
                node_id TEXT PRIMARY KEY,
                registry_id TEXT,
                label TEXT NOT NULL,
                kind TEXT NOT NULL,
                kind_label TEXT NOT NULL,
                namespace TEXT,
                taxon TEXT,
                has_registry_id INTEGER NOT NULL,
                claim_count INTEGER NOT NULL,
                paper_count INTEGER NOT NULL,
                registry_source TEXT,
                registry_type TEXT
            );
            CREATE TABLE links (
                link_id INTEGER PRIMARY KEY,
                link_key TEXT NOT NULL,
                source_id TEXT NOT NULL,
                target_id TEXT NOT NULL,
                directed INTEGER NOT NULL,
                predicate_family TEXT NOT NULL,
                predicate_family_label TEXT NOT NULL,
                status TEXT NOT NULL,
                direction_consensus TEXT NOT NULL,
                directions_agree INTEGER NOT NULL,
                directions_json TEXT NOT NULL,
                independence_rule TEXT NOT NULL,
                claim_count INTEGER NOT NULL,
                paper_count INTEGER NOT NULL,
                supporting_papers TEXT NOT NULL,
                context_json TEXT NOT NULL
            );
            CREATE TABLE claims (
                claim_id TEXT PRIMARY KEY,
                paper_id TEXT NOT NULL,
                claim_kind TEXT NOT NULL,
                claim_type TEXT NOT NULL,
                subject_id TEXT NOT NULL,
                predicate TEXT NOT NULL,
                predicate_label TEXT NOT NULL,
                predicate_family TEXT NOT NULL,
                direction TEXT NOT NULL,
                direction_label TEXT NOT NULL,
                object_id TEXT NOT NULL,
                significance TEXT,
                significance_label TEXT NOT NULL,
                link_key TEXT NOT NULL,
                taxon TEXT,
                disease_context TEXT,
                tissue_context TEXT,
                cell_type_context TEXT,
                context_json TEXT NOT NULL,
                dataset_ids_json TEXT NOT NULL,
                verification_status TEXT NOT NULL,
                verification_status_label TEXT NOT NULL,
                locator_section TEXT,
                locator_figure_or_table TEXT,
                study_design TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO meta VALUES ('1','2026-12-01T00:00:00Z','deadbeef',4,6,3,3,1,2,0,0,'CC BY 4.0')"
        )
        conn.execute(
            "INSERT INTO papers VALUES ('PMC1000001','Paper 1','J',2026,NULL,NULL,'PMC1000001',NULL,'0.4',"
            "'open_access_reuse','CC BY 4.0',0,'contrib-1','papers/01/PMC1000001',2,'2026-12-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO nodes VALUES ('gene:HGNC:11998','HGNC:11998','TP53','gene','Gene','HGNC','NCBITaxon:9606',1,2,2,'hgnc','gene')"
        )
        conn.execute(
            "INSERT INTO nodes VALUES ('disease:MONDO:0005148','MONDO:0005148','type 2 diabetes mellitus','disease','Disease','MONDO',NULL,1,2,2,'mondo','disease')"
        )
        if with_link_bundles:
            conn.executescript(
                """
                CREATE TABLE link_bundles (
                    bundle_id TEXT PRIMARY KEY,
                    layer TEXT NOT NULL,
                    source_cluster_id TEXT NOT NULL,
                    target_cluster_id TEXT NOT NULL,
                    predicate_family TEXT NOT NULL,
                    directed INTEGER NOT NULL,
                    strict_link_count INTEGER NOT NULL,
                    paper_count INTEGER NOT NULL,
                    claim_count INTEGER NOT NULL,
                    context_agreement TEXT NOT NULL,
                    modality_discordant INTEGER NOT NULL,
                    context_diff_json TEXT NOT NULL
                );
                INSERT INTO link_bundles VALUES
                    ('L2:b1','L2','L2:gene:HGNC:11998','L2:disease:MONDO:0005148','regulation',1,3,3,5,'mixed',0,'{}'),
                    ('L2:b2','L2','L2:gene:HGNC:11998','L2:disease:MONDO:0005148','association',0,2,2,2,'mixed',0,'{}'),
                    ('L2:b3','L2','L2:gene:HGNC:11998','L2:disease:MONDO:0005148','regulation',1,1,1,1,'same',0,'{}'),
                    ('L1:b1','L1','L1:gene:HGNC:11998','L1:disease:MONDO:0005148','regulation',1,3,3,5,'mixed',0,'{}');
                """
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


def test_thin_shell_map_page_with_l2_bundles(tmp_path: Path) -> None:
    map_db = _create_map_db(tmp_path / "a4b_map.sqlite", with_link_bundles=True)
    out_dir = tmp_path / "site"

    t0 = time.monotonic()
    summary = shell_pages.build_thin_shell_site(REPO_ROOT, map_db, out_dir)
    elapsed = time.monotonic() - t0

    assert elapsed < 5.0
    assert summary["counts"]["l2_multi_paper_bundles"] == 2

    map_html = (out_dir / "map" / "index.html").read_text(encoding="utf-8")
    assert 'data-claims-map' in map_html
    assert 'role="group" aria-label="Claims map view"' in map_html
    assert 'data-cmap-view="bundle"' in map_html
    assert 'data-cmap-view="gene"' in map_html
    assert 'data-cmap-view="strict"' in map_html
    assert "Cross-paper collapsed (L2)" in map_html
    assert "Gene-unified (L1)" in map_html
    assert "Strict exact links (L0)" in map_html
    assert "1 strict multi-paper edges" in map_html
    assert "2 cross-paper collapsed (L2) multi-paper bundles" in map_html
    assert 'data-cmap-tab="all"' in map_html
    assert 'data-cmap-tab="edge"' in map_html
    assert 'data-cmap-tab="claim"' in map_html
    assert 'data-cmap-tab="undirected"' in map_html
    assert 'data-cmap-dynamic' in map_html
    assert 'data-cmap-empty' in map_html
    assert len(re.findall(r'<script src="\.\./assets/app\.js"></script>', map_html)) == 1
    assert '/api/search?q=TP53' in map_html
    assert '/api/v1/diseases' in map_html
    assert '/api/tiles/meta' in map_html
    assert '/api/papers' in map_html


def test_thin_shell_map_page_without_link_bundles_table(tmp_path: Path) -> None:
    map_db = _create_map_db(tmp_path / "a4b_map.sqlite", with_link_bundles=False)
    out_dir = tmp_path / "site"

    summary = shell_pages.build_thin_shell_site(REPO_ROOT, map_db, out_dir)
    assert summary["counts"]["l2_multi_paper_bundles"] == 0

    map_html = (out_dir / "map" / "index.html").read_text(encoding="utf-8")
    assert "0 cross-paper collapsed (L2) multi-paper bundles" in map_html
    assert 'data-cmap-view="bundle"' in map_html


def test_templates_and_css_contracts() -> None:
    map_body = (REPO_ROOT / "web" / "templates" / "map_body.html").read_text(encoding="utf-8")
    assert 'role="group" aria-label="Claims map view"' in map_body
    assert 'data-cmap-view="bundle"' in map_body
    assert 'data-cmap-view="gene"' in map_body
    assert 'data-cmap-view="strict"' in map_body
    assert "Cross-paper collapsed (L2)" in map_body
    assert "Gene-unified (L1)" in map_body
    assert "Strict exact links (L0)" in map_body
    for attr in ("data-claims-map", "data-cmap-tab", "data-cmap-link", "data-cmap-dynamic", "data-cmap-empty"):
        assert attr in map_body

    net_stage = (REPO_ROOT / "web" / "templates" / "components" / "map_network_stage.html").read_text(encoding="utf-8")
    assert "Cross-paper collapsed (L2)" in net_stage
    assert "Cross-context bundles (L2)" not in net_stage

    css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    for cls in (".cmap-view-bar", ".bundle-status-pill", ".bundle-context-chips", ".bundle-members-drawer", ".bundle-member-item"):
        assert cls in css


def test_app_js_bundle_contract_and_no_inner_html() -> None:
    js_path = REPO_ROOT / "web" / "assets" / "app.js"
    js = js_path.read_text(encoding="utf-8")

    assert "/api/bundle/" in js
    assert "view=" in js
    assert "bundle" in js
    assert "gene" in js
    assert "strict" in js
    assert "Exact same-context edge" in js
    assert "Cross-context convergence (" in js
    assert "Directions differ across contexts" in js
    assert "Load more strict links" in js
    assert "View in strict mode" in js
    assert "sample_members" in js
    assert "innerHTML" not in js

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available for syntax check")
    subprocess.run([node_bin, "--check", str(js_path)], check=True, capture_output=True, text=True)


def test_app_js_bundle_view_drawer_pagination_and_fallbacks_in_node(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available for runtime check")

    js_path = REPO_ROOT / "web" / "assets" / "app.js"
    runner = tmp_path / "b1_runner.js"
    runner.write_text(
        r"""
'use strict';
const fs = require('fs');
const vm = require('vm');
const appPath = process.argv[2];
const code = fs.readFileSync(appPath, 'utf8');
const violations = [];
const fetched = [];

class El {
  constructor(tag, attrs) {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.attrs = {};
    this.style = {};
    this._text = '';
    this._className = '';
    this._value = '';
    this.hidden = false;
    this.open = false;
    this.listeners = {};
    this.classList = {
      toggle() {},
      contains() { return false; },
      add() {},
      remove() {},
    };
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === 'class') this._className = v;
      else if (k === 'hidden') this.hidden = true;
      else this.attrs[k] = String(v);
    }
  }
  get className() { return this._className; }
  set className(v) { this._className = String(v); }
  get value() { return this._value; }
  set value(v) { this._value = String(v); }
  set innerHTML(_v) { violations.push('innerHTML'); }
  get firstChild() { return this.children[0] || null; }
  get childNodes() { return this.children; }
  get textContent() {
    if (this.tagName === '#TEXT') return this._text;
    return this.children.map((c) => c.textContent || '').join('');
  }
  set textContent(v) {
    const t = new El('#text');
    t._text = String(v == null ? '' : v);
    this.children = [t];
  }
  appendChild(ch) { this.children.push(ch); return ch; }
  removeChild(ch) { this.children = this.children.filter((x) => x !== ch); return ch; }
  setAttribute(k, v) {
    if (/^on/i.test(k)) violations.push('on-attr:' + k);
    this.attrs[k] = String(v);
  }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  fire(type, ev) { (this.listeners[type] || []).forEach((fn) => fn(Object.assign({ type, target: this }, ev || {}))); }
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

function makeRoot() {
  const root = new El('section', { 'data-claims-map': '', 'data-total-links': '3' });
  const count = new El('span', { id: 'claims-map-count' });
  const input = new El('input', { id: 'claims-map-filter' });
  const vBundle = new El('button', { 'data-cmap-view': 'bundle', 'aria-pressed': 'true' });
  const vGene = new El('button', { 'data-cmap-view': 'gene', 'aria-pressed': 'false' });
  const vStrict = new El('button', { 'data-cmap-view': 'strict', 'aria-pressed': 'false' });
  const tAll = new El('button', { 'data-cmap-tab': 'all', 'aria-selected': 'true' });
  const dyn = new El('div', { 'data-cmap-dynamic': '', hidden: true });
  const empty = new El('div', { 'data-cmap-empty': '', 'data-total-links': '3', 'data-preview-cap': '0', hidden: true });
  const nodeChip = new El('span', { 'data-cmap-node-label': 'TP53', 'data-cmap-node-id': 'gene:HGNC:11998' });
  [count, input, vBundle, vGene, vStrict, tAll, dyn, empty, nodeChip].forEach((c) => root.appendChild(c));
  return { root, count, input, vBundle, vGene, vStrict, tAll, dyn, empty, nodeChip };
}

function findButtons(el, label) {
  return el.querySelectorAll('button').filter((b) => b.textContent === label);
}

async function settle() {
  for (let i = 0; i < 10; i++) await new Promise((r) => setImmediate(r));
}

function runScenario(fetchImpl) {
  const dom = makeRoot();
  const byId = { 'claims-map-filter': dom.input, 'claims-map-count': dom.count };
  const body = new El('body');
  body.appendChild(dom.root);
  const sandbox = {
    URLSearchParams,
    console,
    setTimeout: () => 1,
    clearTimeout: () => {},
    matchMedia: () => ({ matches: false, addEventListener() {} }),
    location: { search: '', hash: '', protocol: 'https:' },
    window: { location: { search: '', hash: '', protocol: 'https:' }, matchMedia: () => ({ matches: false, addEventListener() {} }) },
    document: {
      readyState: 'complete',
      documentElement: new El('html'),
      body,
      getElementById: (id) => byId[id] || null,
      querySelector: (sel) => (sel === '[data-claims-map]' ? dom.root : null),
      querySelectorAll: (sel) => dom.root.querySelectorAll(sel),
      createElement: (tag) => new El(tag),
      createTextNode: (t) => { const el = new El('#text'); el._text = String(t); return el; },
      addEventListener() {},
    },
    fetch: (url) => {
      fetched.push(url);
      return fetchImpl(url);
    },
  };
  sandbox.window.fetch = sandbox.fetch;
  vm.runInNewContext(code, sandbox, { filename: 'app.js' });
  return dom;
}

function okJson(obj) {
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(obj) });
}
function errStatus(status) {
  return Promise.resolve({ ok: false, status, json: () => Promise.resolve({}) });
}

(async () => {
  // Scenario 1: Default bundle view, context-diff chips, lazy drawer pagination, strict mode click, gene view
  const dom1 = runScenario((url) => {
    if (url === '/api/health') return okJson({ api_version: '1', ok: true, build_commit: 'abc', indexed_links: 3 });
    if (url === '/api/search?q=&kind=link&view=bundle&page=1') {
      return okJson({
        api_version: '1',
        view: 'bundle',
        total: 2,
        has_more: false,
        links: [
          {
            id: 'b1',
            src: 'TP53',
            tgt: 'Apoptosis',
            src_mod: 'protein',
            tgt_mod: '',
            pf: 'regulation',
            pfl: 'regulates',
            dir: true,
            st: 'claim',
            n_papers: 3,
            n_claims: 4,
            da: false,
            dirs: ['increase', 'decrease'],
            bundle: {
              bundle_id: 'L2:b1',
              layer: 'L2',
              status: 'related_across_contexts',
              strict_link_count: 2,
              has_strict_edge: false,
              context_diff: { species: ['human', 'mouse'], tissues: { liver: 2, lung: 1 }, forms: 'wild_type' },
              sample_members: [{ src: 'TP53', tgt: 'Apoptosis', pfl: 'regulates', n_papers: 1, n_claims: 1, ctx: 'fallback ctx' }],
            },
          },
          {
            id: 'b2',
            src: 'BRCA1',
            tgt: 'DNA repair',
            pf: 'regulation',
            pfl: 'promotes',
            dir: true,
            st: 'edge',
            n_papers: 2,
            n_claims: 2,
            da: true,
            dirs: ['increase'],
            bundle: {
              bundle_id: 'L2:b2',
              layer: 'L2',
              status: 'same_context',
              strict_link_count: 1,
              has_strict_edge: true,
              context_diff: { diseases: ['breast cancer'] },
              sample_members: [{ src: 'BRCA1', tgt: 'DNA repair', pfl: 'promotes', n_papers: 2, n_claims: 2, ctx: 'sample b2 ctx' }],
            },
          },
        ],
      });
    }
    if (url === '/api/bundle/L2%3Ab1?page=1') {
      return okJson({
        api_version: '1',
        bundle_id: 'L2:b1',
        layer: 'L2',
        total: 2,
        page: 1,
        page_size: 1,
        has_more: true,
        members: [{ src: 'TP53', tgt: 'Apoptosis', src_mod: 'protein', form: 'phospho', pfl: 'regulates', n_papers: 2, n_claims: 2, ctx: 'human liver', comparator: 'vs DMSO', rule: 'independent papers', datasets: ['GSE1'], papers: [{ id: 'PMC1', year: 2025, datasets: ['GSE1'], claims: [['PMC1.c1', 'increases', 'increase', 'significant']] }] }],
      });
    }
    if (url === '/api/bundle/L2%3Ab1?page=2') {
      return okJson({
        api_version: '1',
        bundle_id: 'L2:b1',
        layer: 'L2',
        total: 2,
        page: 2,
        page_size: 1,
        has_more: false,
        members: [{ src: 'TP53', tgt: 'Apoptosis', src_mod: 'mRNA', pfl: 'regulates', n_papers: 1, n_claims: 2, ctx: 'mouse lung', rule: 'same study' }],
      });
    }
    if (url === '/api/bundle/L2%3Ab2?page=1') return errStatus(404);
    if (url.startsWith('/api/search?q=TP53%20Apoptosis&kind=link&view=strict&page=1')) {
      return okJson({ api_version: '1', view: 'strict', total: 1, has_more: false, links: [] });
    }
    if (url === '/api/links?node=gene%3AHGNC%3A11998&view=gene&page=1') {
      return okJson({ api_version: '1', view: 'gene', total: 0, has_more: false, links: [] });
    }
    if (url === '/api/search?q=&kind=link&view=strict&page=1' || url === '/api/search?q=TP53&kind=link&view=strict&page=1') {
      return okJson({ api_version: '1', view: 'strict', total: 0, has_more: false, links: [] });
    }
    return errStatus(404);
  });
  await settle();
  const s1Text = dom1.dyn.textContent;
  const rows1 = dom1.dyn.querySelectorAll('details');
  rows1[0].open = true;
  rows1[0].fire('toggle');
  await settle();
  const drawerPage1 = rows1[0].textContent;
  const moreBtn = findButtons(rows1[0], 'Load more strict links')[0];
  moreBtn.click();
  await settle();
  const drawerPage2 = rows1[0].textContent;

  // Fallback drawer on 404
  rows1[1].open = true;
  rows1[1].fire('toggle');
  await settle();
  const fallbackText = rows1[1].textContent;

  // Gene view node lookup vs text search
  dom1.vGene.click();
  await settle();
  dom1.nodeChip.click();
  await settle();
  const geneNodeUrls = fetched.slice();
  dom1.input.value = 'TP53';
  dom1.input.fire('input');
  await settle();
  const geneTextCount = dom1.count.textContent;

  // View in strict mode button
  dom1.input.value = '';
  dom1.vBundle.click();
  await settle();
  const freshRow = dom1.dyn.querySelectorAll('details')[0];
  findButtons(freshRow, 'View in strict mode')[0].click();
  await settle();
  const strictPressedAfterBtn = dom1.vStrict.getAttribute('aria-pressed');
  const filterAfterBtn = dom1.input.value;

  // Scenario 2: /api/search?view=bundle returns 400 -> automatic fallback to strict
  const fetched2Start = fetched.length;
  const dom2 = runScenario((url) => {
    if (url === '/api/health') return okJson({ api_version: '1', ok: true, build_commit: 'abc', indexed_links: 3 });
    if (url.includes('view=bundle')) return errStatus(400);
    if (url.includes('view=strict')) return okJson({ api_version: '1', view: 'strict', total: 0, has_more: false, links: [] });
    return errStatus(404);
  });
  await settle();
  const fallback2Urls = fetched.slice(fetched2Start);
  const strictPressedAfter400 = dom2.vStrict.getAttribute('aria-pressed');

  process.stdout.write(JSON.stringify({
    violations,
    s1Text,
    drawerPage1,
    drawerPage2,
    fallbackText,
    geneNodeUrls,
    geneTextCount,
    strictPressedAfterBtn,
    filterAfterBtn,
    fallback2Urls,
    strictPressedAfter400,
    allFetched: fetched,
  }));
})().catch((e) => { console.error(e); process.exit(1); });
""",
        encoding="utf-8",
    )
    proc = subprocess.run([node_bin, str(runner), str(js_path)], capture_output=True, text=True, check=True)
    import json
    out = json.loads(proc.stdout)

    assert out["violations"] == []
    assert "Cross-context convergence (3 papers · 2 strict links)" in out["s1Text"]
    assert "Directions differ across contexts" in out["s1Text"]
    assert "Exact same-context edge" in out["s1Text"]
    assert "Species: human, mouse" in out["s1Text"]
    assert "Tissue: liver: 2, lung: 1" in out["s1Text"]
    assert "Form: wild_type" in out["s1Text"]
    assert "Disease: breast cancer" in out["s1Text"]

    assert "human liver" in out["drawerPage1"]
    assert "vs DMSO" in out["drawerPage1"]
    assert "phospho" in out["drawerPage1"]
    assert "GSE1" in out["drawerPage1"]
    assert "Load more strict links" in out["drawerPage1"]
    assert "mouse lung" in out["drawerPage2"]
    assert "same study" in out["drawerPage2"]

    assert "sample b2 ctx" in out["fallbackText"]
    assert "embedded sample" in out["fallbackText"]

    assert "/api/links?node=gene%3AHGNC%3A11998&view=gene&page=1" in out["geneNodeUrls"]
    assert "Gene-unified (L1) applies to node lookups" in out["geneTextCount"]
    assert out["strictPressedAfterBtn"] == "true"
    assert out["filterAfterBtn"] == "TP53 Apoptosis"

    assert any("view=bundle" in u for u in out["fallback2Urls"])
    assert any("view=strict" in u for u in out["fallback2Urls"])
    assert out["strictPressedAfter400"] == "true"

