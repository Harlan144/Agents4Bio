"""Tests for the static Paper Viewer page (`paper/index.html`), FNV-1a paper shards, and client JS."""

from __future__ import annotations

import ctypes
import html as html_lib
import html.parser
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
from typing import Any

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
import web.paper_pages as paper_pages  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, with_synth_ot_registry  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"
HOSTILE = "<img src=x onerror=alert(1)>\"'</script><script>alert(2)</script>&acct"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def views(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("paper_viewer_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=["open_core", "share_alike"])
    return out / "views"


def _js_imul_fnv1a_byte(paper_id: str) -> str:
    """Exact Python simulation of JS `Math.imul(h ^ b, 0x01000193) >>> 0` over UTF-8 bytes."""
    h = 0x811C9DC5
    for b in paper_id.encode("utf-8"):
        xor_signed = ctypes.c_int32(h ^ b).value
        prod_signed = ctypes.c_int32(xor_signed * ctypes.c_int32(0x01000193).value).value
        h = ctypes.c_uint32(prod_signed).value
    return f"{h & 0xFF:02x}"


def _write_v03_entry(
    papers_root: Path,
    paper_id: str,
    *,
    contributor: str | None = "fake_alice",
    title: str | None = None,
    access_status: str = "open_access_reuse",
    license_str: str = "CC-BY-4.0",
    quote_txt: str | None = "FAKE quoted finding from results.",
    authors: list[str] | None = None,
    retracted: bool = False,
    doi: str | None = None,
    claim_type: str = "quantitative_result",
    author_certainty: str = "demonstrated",
    qualifiers: dict[str, Any] | None = None,
    extra_paper: dict[str, Any] | None = None,
    n_claims: int = 1,
) -> Path:
    dest = papers_root / paper_id[:7] / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.3", "paper_id": paper_id}
    paper_doc: dict[str, Any] = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmcid": paper_id,
        "doi": doi if doi is not None else f"10.1234/fake.{paper_id.lower()}",
        "title": title or f"FAKE study for {paper_id}",
        "year": 2026,
        "journal": "FAKE Journal of Testing",
        "access_status": access_status,
        "license": license_str,
        "retracted": retracted,
    }
    if extra_paper:
        paper_doc.update(extra_paper)
    if authors is not None:
        paper_doc["authors"] = authors
    if contributor is not None:
        paper_doc["provenance"] = {
            "contributor": contributor,
            "agent": "fake-agent",
            "model": "fake-model-1",
        }
    contexts = [
        {
            "context_id": "ctx1",
            "taxon": HUMAN,
            "anatomy": [{"kind": "anatomy", "label": "FAKE_HIPPOCAMPUS"}],
            "cell_type": [{"kind": "cell_type", "label": "FAKE_NEURON"}],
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
    claims = []
    for i in range(n_claims):
        locator: dict[str, Any] = {"section": "Results", "figure_or_table": "Table 1"}
        if quote_txt is not None:
            locator["quote"] = quote_txt
        claim_doc: dict[str, Any] = {
            "claim_id": f"{paper_id}.c{i + 1:02d}",
            "subject": {"kind": "rna", "label": f"FAKE_GENE_ALPHA_{i + 1}"},
            "predicate": "increases",
            "object": {"kind": "disease", "label": "FAKE_TRAIT_BETA"},
            "direction": "increase",
            "comparison": {"type": "two_group", "comparator": {"label": "FAKE_CTRL"}},
            "context_id": "ctx1",
            "significance": "significant",
            "claim_type": claim_type,
            "asserted_strength": "associational",
            "author_certainty": author_certainty,
            "backed_by": ["exp1"],
            "reported_stats": {"p_value": 1.5e-5, "fold_change": 2.4},
            "rests_on": "text",
            "locator": locator,
        }
        if qualifiers is not None:
            claim_doc["qualifiers"] = qualifiers
        claims.append(claim_doc)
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


def _listing_export(papers_root: Path, *paper_ids: str) -> dict[str, Any]:
    entries = []
    for pid in paper_ids:
        entries.append(
            {
                "paper_id": pid,
                "entry_rel": f"papers/{pid[:7]}/{pid}",
                "title": f"FAKE study for {pid}",
                "journal": "FAKE Journal",
                "contributor": "fake_alice",
                "retracted": False,
            }
        )
    return {"papers": entries, "excluded_entries": []}


def _find_node_binary() -> Path | None:
    on_path = shutil.which("node")
    if on_path:
        return Path(on_path)
    for cand in (
        Path(sys.executable).resolve().parents[2] / "a4b_node" / "bin" / "node",
        Path.home() / ".conda" / "envs" / "a4b_node" / "bin" / "node",
    ):
        if cand.is_file():
            return cand
    return None


class _DomTreeParser(html.parser.HTMLParser):
    VOID = {"input", "br", "img", "meta", "link", "hr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root: dict[str, Any] = {"tag": "root", "attrs": {}, "children": []}
        self.stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        el = {"tag": tag, "attrs": {k: ("" if v is None else v) for k, v in attrs}, "children": []}
        self.stack[-1]["children"].append(el)
        if tag not in self.VOID:
            self.stack.append(el)

    def handle_endtag(self, tag: str) -> None:
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i]["tag"] == tag:
                del self.stack[i:]
                return

    def handle_data(self, data: str) -> None:
        if data.strip():
            self.stack[-1]["children"].append(data)


def _find_attr_node(el: dict[str, Any], attr: str) -> dict[str, Any] | None:
    if attr in el["attrs"]:
        return el
    for c in el["children"]:
        if isinstance(c, dict):
            hit = _find_attr_node(c, attr)
            if hit is not None:
                return hit
    return None


def _drop_tag(el: dict[str, Any], tag: str) -> dict[str, Any]:
    kids = [c if isinstance(c, str) else _drop_tag(c, tag) for c in el["children"] if isinstance(c, str) or c["tag"] != tag]
    return {**el, "children": kids}


_VIEWER_NODE_HARNESS = r"""
'use strict';
const fs = require('fs');
const vm = require('vm');
const jsPath = process.argv[2];
const spec = JSON.parse(fs.readFileSync(0, 'utf8'));
const script = new vm.Script(fs.readFileSync(jsPath, 'utf8'), { filename: 'paper_viewer.js' });

function runOne(run) {
  const violations = [];
  const touched = [];
  const attrWrites = [];
  const classWrites = [];
  const fetched = [];
  const copied = [];

  class El {
    constructor(tag, attrs) {
      this.tagName = String(tag).toUpperCase();
      this.children = [];
      this.attrs = {};
      this.style = {};
      this._text = '';
      this._className = '';
      this.value = '';
      this.type = '';
      this.hidden = false;
      this.listeners = {};
      this.parentElement = null;
      const self = this;
      this.classList = {
        toggle(c, on) {
          const s = new Set(self._className.split(/\s+/).filter(Boolean));
          if (on === undefined ? !s.has(c) : on) s.add(c);
          else s.delete(c);
          self._className = Array.from(s).join(' ');
        },
        contains(c) { return self._className.split(/\s+/).includes(c); },
        add(c) { classWrites.push(String(c)); this.toggle(c, true); },
        remove(c) { this.toggle(c, false); }
      };
      for (const [k, v] of Object.entries(attrs || {})) {
        if (k === 'class') this._className = v;
        else this.attrs[k] = v;
      }
    }
    get className() { return this._className; }
    set className(v) { classWrites.push(String(v)); this._className = String(v); }
    get innerHTML() { return ''; }
    set innerHTML(v) { violations.push(['innerHTML', String(v).slice(0, 200)]); }
    get outerHTML() { return ''; }
    set outerHTML(v) { violations.push(['outerHTML', String(v).slice(0, 200)]); }
    insertAdjacentHTML(p, v) { violations.push(['insertAdjacentHTML', String(v).slice(0, 200)]); }
    get firstChild() { return this.children[0] || null; }
    get textContent() {
      if (this.children.length === 0) return this._text;
      return this.children.map(c => c.textContent || '').join('');
    }
    set textContent(v) { this.children = []; this._text = String(v == null ? '' : v); }
    appendChild(ch) { ch.parentElement = this; this.children.push(ch); return ch; }
    removeChild(ch) { const i = this.children.indexOf(ch); if (i >= 0) this.children.splice(i, 1); return ch; }
    setAttribute(k, v) { attrWrites.push([String(k), String(v)]); this.attrs[k] = String(v); }
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
    removeAttribute(k) { delete this.attrs[k]; }
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
    fire(type, ev) { (this.listeners[type] || []).forEach(fn => fn(Object.assign({ type, preventDefault() {} }, ev || {}))); }
    click() { this.fire('click', { target: this }); }
    select() {}
    focus() {}
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
    querySelectorAll(sel) {
      const out = [];
      const walk = (node) => { for (const ch of node.children) { if (matches(ch, sel)) out.push(ch); walk(ch); } };
      walk(this);
      return out;
    }
  }

  function matches(el, sel) {
    const m = sel.match(/^(\w+)?(?:\.([\w-]+))?(?:\[([^=\]]+)(?:="([^"]*)")?\])?$/);
    if (!m) throw new Error('unsupported selector: ' + sel);
    if (m[1] && el.tagName !== m[1].toUpperCase()) return false;
    if (m[2] && !el._className.split(/\s+/).includes(m[2])) return false;
    if (m[3]) {
      const v = el.getAttribute(m[3]);
      if (m[4] !== undefined ? v !== m[4] : v === null) return false;
    }
    return true;
  }

  function build(node) {
    if (typeof node === 'string') { const t = new El('#text'); t._text = node; return t; }
    const el = new El(node.tag, node.attrs);
    for (const ch of node.children || []) el.appendChild(build(ch));
    return el;
  }

  const page = build(spec.root);
  const body = new El('body');
  body.appendChild(page);
  function trap(name) { return { get() { touched.push(name); return undefined; }, configurable: true }; }

  const document = {
    readyState: 'complete',
    body,
    createElement: (tag) => new El(tag),
    createTextNode: (t) => { const n = new El('#text'); n._text = String(t); return n; },
    querySelector: (sel) => (matches(page, sel) ? page : page.querySelector(sel)),
    querySelectorAll: (sel) => (matches(page, sel) ? [page] : []).concat(page.querySelectorAll(sel)),
    addEventListener: () => {},
    execCommand: () => true,
    write: (s) => violations.push(['document.write', String(s).slice(0, 200)])
  };
  let title = '';
  Object.defineProperty(document, 'title', { get() { return title; }, set(v) { title = String(v); } });
  ['referrer', 'cookie', 'URL', 'documentURI', 'baseURI', 'domain'].forEach(k => Object.defineProperty(document, k, trap('document.' + k)));
  const location = { search: run.search || '', hash: run.hash || '' };
  const win = { location, setTimeout: () => 0, addEventListener: () => {} };
  ['localStorage', 'sessionStorage', 'history', 'name', 'opener', 'parent', 'top', 'open'].forEach(k => Object.defineProperty(win, k, trap('window.' + k)));

  const sandbox = {
    document,
    window: win,
    URLSearchParams,
    navigator: { clipboard: { writeText: (t) => { copied.push(String(t)); return Promise.resolve(); } } },
    setTimeout: () => 0,
    console
  };
  if (spec.textencoder) sandbox.TextEncoder = TextEncoder;

  const ctx = vm.createContext(sandbox);
  const ctxJSONParse = vm.runInContext('JSON.parse', ctx);
  const protoBefore = vm.runInContext('Object.getOwnPropertyNames(Object.prototype).join(",")', ctx);

  sandbox.fetch = (src) => {
    const url = String(src);
    fetched.push(url);
    if (run.fetch_mode === 'reject') return Promise.reject(new Error('network'));
    if (run.fetch_mode === '500') return Promise.resolve({ ok: false, status: 500, json: () => Promise.reject(new Error('500')) });
    const shards = run.shards || {};
    if (!Object.prototype.hasOwnProperty.call(shards, url)) {
      return Promise.resolve({ ok: false, status: 404, json: () => Promise.reject(new Error('404')) });
    }
    return Promise.resolve({ ok: true, status: 200, json: () => new Promise((res, rej) => { try { res(ctxJSONParse(shards[url])); } catch (e) { rej(e); } }) });
  };

  script.runInContext(ctx);

  function snap() {
    const count = page.querySelector('.paper-viewer-count');
    const rev = page.querySelector('.paper-viewer-reviews');
    const act = page.querySelector('.paper-viewer-actions');
    return {
      text: page.textContent,
      count: count ? count.textContent : null,
      hasReviewsBox: Boolean(rev),
      reviewsText: rev ? rev.textContent : null,
      actionButtons: act ? act.children.map(ch => ({ tag: ch.tagName, cls: ch.className, text: ch.textContent })) : [],
      claims: page.querySelectorAll('article.paper-viewer-claim').map(c => {
        const head = c.querySelector('.paper-viewer-claim-head');
        const summary = c.querySelector('.paper-viewer-claim-summary');
        const details = c.querySelector('details.paper-viewer-claim-details');
        const dSum = details ? details.querySelector('summary') : null;
        return {
          hidden: c.hidden,
          text: c.textContent,
          firstChildTag: c.children[0] ? c.children[0].tagName : null,
          firstChildClass: c.children[0] ? c.children[0].className : null,
          summaryText: summary ? summary.textContent : null,
          hasDetails: Boolean(details),
          detailsSummaryText: dSum ? dSum.textContent : null,
          detailsText: details ? details.textContent : null,
          headPills: head
            ? head.children
                .filter(ch => ch.tagName === 'SPAN' && (ch.className.includes('direction-pill') || ch.className.includes('status-pill')))
                .map(ch => ({ cls: ch.className, text: ch.textContent }))
            : [],
        };
      }),
      quotes: page.querySelectorAll('blockquote').map(q => q.textContent),
      links: page.querySelectorAll('a').map(a => a.getAttribute('href')),
      dirClasses: page.querySelectorAll('span.direction-pill').map(s => s.className),
      statusClasses: page.querySelectorAll('span.status-pill').map(s => s.className),
    };
  }

  return new Promise((resolve) => {
    setImmediate(() => setImmediate(() => setImmediate(async () => {
      const results = [];
      for (const [verb, arg] of run.actions || []) {
        await new Promise(r => setImmediate(r));
        if (verb === 'filter') {
          const i = page.querySelector('input.search-field');
          if (i) { i.value = String(arg); i.fire('input'); }
          results.push(snap());
        } else if (verb === 'copy') {
          const b = page.querySelector('button.btn-secondary-sm');
          if (b) b.click();
          await new Promise(rr => setImmediate(rr));
          results.push({ copied: copied.slice() });
        }
      }
      await new Promise(r => setImmediate(r));
      const protoAfter = vm.runInContext('Object.getOwnPropertyNames(Object.prototype).join(",")', ctx);
      const polluted = vm.runInContext('(function(){var o={};return ["polluted","x"].filter(function(k){return k in o;});})()', ctx);
      resolve({
        fetched,
        final: snap(),
        results,
        violations,
        touched,
        attr_writes: attrWrites,
        class_writes: classWrites,
        proto_changed: protoBefore !== protoAfter,
        polluted
      });
    })));
  });
}

(async () => {
  const out = [];
  for (const run of spec.runs) out.push(await runOne(run));
  process.stdout.write(JSON.stringify(out));
})();
"""


def _run_viewer_js(tmp_path: Path, runs: list[dict[str, Any]], *, textencoder: bool = True) -> list[dict[str, Any]]:
    node_bin = _find_node_binary()
    if node_bin is None:
        pytest.skip("Node runtime not found")
    p = _DomTreeParser()
    p.feed(paper_pages.render_paper_viewer_body("https://agents4bio.com"))
    root = _find_attr_node(_drop_tag(p.root, "noscript"), "data-paper-viewer")
    assert root is not None
    harness_path = tmp_path / "viewer_harness.js"
    harness_path.write_text(_VIEWER_NODE_HARNESS, encoding="utf-8")
    spec = {"root": root, "runs": runs, "textencoder": textencoder}
    proc = subprocess.run(
        [str(node_bin), str(harness_path), str(REPO_ROOT / "web" / "assets" / "paper_viewer.js")],
        input=json.dumps(spec, ensure_ascii=True),
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
        timeout=60,
        check=True,
    )
    return json.loads(proc.stdout)


def test_fnv1a_shard_key_parity_across_20_pmcids() -> None:
    pmcids = [f"PMC{1000001 + i * 7919}" for i in range(20)]
    js_src = (REPO_ROOT / "web" / "assets" / "paper_viewer.js").read_text(encoding="utf-8")
    assert "0x811c9dc5" in js_src
    assert "0x01000193" in js_src
    assert "Math.imul" in js_src
    assert ">>> 0" in js_src

    for pid in pmcids:
        py_key = paper_pages.paper_shard_key(pid)
        js_key = _js_imul_fnv1a_byte(pid)
        assert re.fullmatch(r"^[0-9a-f]{2}$", py_key)
        assert py_key == js_key


def test_paper_viewer_js_and_css_security_guards() -> None:
    js_src = (REPO_ROOT / "web" / "assets" / "paper_viewer.js").read_text(encoding="utf-8")
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "blockquote"):
        assert forbidden not in js_src
    assert "/^PMC[0-9]{1,12}$/" in js_src
    assert "https://github.com/" in js_src
    assert "https://europepmc.org/" in js_src

    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    css_no_comments = re.sub(r"/\*.*?\*/", "", site_css, flags=re.S)
    assert not re.findall(r"#[0-9A-Fa-f]{3,8}\b", css_no_comments)
    assert ".paper-viewer" in site_css
    assert ".direction-pill" in site_css
    assert ".paper-viewer-claim-summary" in site_css
    assert ".paper-viewer-claim-details" in site_css
    assert ".paper-viewer-detail-list" in site_css
    for selector in (
        ".paper-viewer-actions .btn-primary",
        ".paper-viewer-actions .btn-secondary-sm",
        ".map-download-actions .btn-primary",
        ".map-download-actions .btn-secondary-sm",
        ".share-actions .btn-primary",
        ".share-actions .btn-secondary-sm",
    ):
        assert selector in site_css
    assert ".hero-opening-home .join-command-bar .btn-primary" in site_css
    assert "theme" not in site_css.split("Phone header: one row", 1)[1]


def test_paper_viewer_build_shards_no_quotes_doi_xss_and_links(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    e_reuse = _write_v03_entry(
        papers_root,
        "PMC0000981",
        contributor="fake_alice",
        title=f"FAKE open reuse paper {HOSTILE}",
        access_status="open_access_reuse",
        license_str="CC-BY-4.0",
        quote_txt=f"FAKE open reuse quote {HOSTILE}",
        retracted=True,
        claim_type="hypothesis",
        author_certainty="speculated",
        qualifiers={"assay_level": "qPCR", "threshold": 2},
    )
    e_noreuse = _write_v03_entry(
        papers_root,
        "PMC0000982",
        contributor="fake_alice",
        title="FAKE no-reuse study",
        access_status="free_to_read_no_reuse",
        license_str="CC-BY-NC-4.0",
        quote_txt=None,
        doi="not a valid doi",
    )
    assert validate_entry(e_reuse, reg=reg) == []
    assert validate_entry(e_noreuse, reg=reg) == []

    exp_dir = tmp_path / "export"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)

    # Inject a demo PMC0000001 folder + a non-reuse quote on disk AFTER export_site_data
    _write_v03_entry(
        papers_root,
        "PMC0000001",
        contributor="demo_seed",
        title="FAKE demo paper should be skipped",
    )
    noreuse_claims_path = e_noreuse / "claims.yaml"
    noreuse_claims_doc = yaml.safe_load(noreuse_claims_path.read_text(encoding="utf-8"))
    noreuse_claims_doc["claims"][0]["locator"]["quote"] = "FORBIDDEN_NO_REUSE_QUOTE_TEXT"
    noreuse_claims_path.write_text(yaml.safe_dump(noreuse_claims_doc, sort_keys=False), encoding="utf-8")

    site_dir = tmp_path / "dist"
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        site_url="https://agents4bio.com",
        github_repo="example-org/Agents4Bio",
        built_at="2026-12-08 12:00 UTC",
        papers_root=papers_root,
    )

    viewer_html_path = site_dir / "paper" / "index.html"
    assert viewer_html_path.is_file()
    viewer_html = viewer_html_path.read_text(encoding="utf-8")
    assert '<script src="../assets/paper_viewer.js"></script>' in viewer_html
    assert "data-paper-viewer" in viewer_html
    assert 'data-shards-base="../papers/shards/"' in viewer_html
    assert "<noscript>" in viewer_html and "../papers/index.html" in viewer_html
    assert (site_dir / "assets" / "paper_viewer.js").is_file()

    manifest_path = site_dir / "papers" / "shards" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest == {"v": 1, "hash": "fnv1a_256", "paper_count": 2, "shard_count": 2 if paper_pages.paper_shard_key("PMC0000981") != paper_pages.paper_shard_key("PMC0000982") else 1}

    shard_reuse_path = site_dir / "papers" / "shards" / f"{paper_pages.paper_shard_key('PMC0000981')}.json"
    shard_noreuse_path = site_dir / "papers" / "shards" / f"{paper_pages.paper_shard_key('PMC0000982')}.json"
    reuse_rec = json.loads(shard_reuse_path.read_text(encoding="utf-8"))["papers"]["PMC0000981"]
    noreuse_rec = json.loads(shard_noreuse_path.read_text(encoding="utf-8"))["papers"]["PMC0000982"]

    assert HOSTILE in reuse_rec["title"]
    assert reuse_rec["retracted"] is True
    assert reuse_rec["doi"] == "10.1234/fake.pmc0000981"
    assert reuse_rec["github_url"] == "https://github.com/example-org/Agents4Bio/tree/main/papers/PMC0000/PMC0000981"
    assert reuse_rec["epmc_url"] == "https://europepmc.org/article/PMC/PMC0000981"
    assert reuse_rec["claims"][0]["sentence"] == "FAKE_GENE_ALPHA_1 increases FAKE_TRAIT_BETA"
    assert reuse_rec["claims"][0]["locator"] == "Results \u00b7 Table 1"
    assert reuse_rec["claims"][0]["author_certainty"] == "speculated"
    assert "measured as: qPCR" in reuse_rec["claims"][0]["qualifiers"]
    assert "threshold: 2" in reuse_rec["claims"][0]["qualifiers"]

    # O1 ruling: NO verbatim quote reaches ANY shard (neither open-access nor no-reuse)
    assert "quote" not in reuse_rec["claims"][0]
    assert "quote" not in noreuse_rec["claims"][0]
    assert noreuse_rec["doi"] is None
    assert noreuse_rec["retracted"] is False
    all_shards_txt = "\n".join(p.read_text(encoding="utf-8") for p in (site_dir / "papers" / "shards").glob("*.json"))
    assert "FAKE open reuse quote" not in all_shards_txt
    assert "FORBIDDEN_NO_REUSE_QUOTE_TEXT" not in all_shards_txt
    assert "PMC0000001" not in all_shards_txt

    papers_html = (site_dir / "papers" / "index.html").read_text(encoding="utf-8")
    assert 'href="../paper/index.html?id=PMC0000981"' in papers_html
    assert 'href="../paper/index.html?id=PMC0000982"' in papers_html

    live_html = (site_dir / "live" / "index.html").read_text(encoding="utf-8")
    assert 'href="../paper/index.html?id=PMC0000981"' in live_html

    contrib_html = (site_dir / "contributors" / "fake_alice" / "index.html").read_text(encoding="utf-8")
    assert 'href="../../paper/index.html?id=PMC0000981"' in contrib_html
    assert "FAKE open reuse paper" in contrib_html
    assert "<script>alert(2)</script>" not in contrib_html
    assert "<img src=x" not in contrib_html

    # b03: hostile title on contributor page (timeline and table) must be HTML-escaped
    rendered_contrib = web_build._render_contributor_body(
        "fake_alice",
        1,
        1,
        11,
        [
            {
                "paper_id": "PMC0000981",
                "title": f"Hostile {HOSTILE}",
                "year": 2026,
                "claims": 1,
                "points": 11,
                "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC0000981/",
                "entry_rel": "papers/PMC0000/PMC0000981",
                "retracted": False,
            }
        ],
        "2026-12-08 12:00 UTC",
        viewer_paper_ids={"PMC0000981"},
    )
    assert rendered_contrib.count(web_build.e(f"Hostile {HOSTILE}")) == 2
    assert "<script>alert(2)</script>" not in rendered_contrib
    assert "<img src=x" not in rendered_contrib


def test_build_paper_shards_allow_list_symlinks_excluded_and_unreadable(tmp_path: Path) -> None:
    real_papers = tmp_path / "real_papers"
    outside_entry = tmp_path / "outside_secret"
    _write_v03_entry(real_papers, "PMC0000985", authors=["Author One", "Author Two", "Author Three", "Author Four"])
    _write_v03_entry(outside_entry, "PMC0000986")
    # Unlisted entry on disk (even with 5000 claims) must not be walked or published
    _write_v03_entry(real_papers, "PMC0000955", n_claims=1500, title="UNLISTED_ON_DISK")

    export_ok = _listing_export(real_papers, "PMC0000985")
    shards = paper_pages.build_paper_shards(
        export_ok,
        real_papers,
        github_repo="example-org/Agents4Bio",
        papers_meta={"by_paper": {}},
        format_context_fn=web_build._format_context_summary,
    )
    manifest = json.loads(shards["papers/shards/manifest.json"])
    assert manifest["paper_count"] == 1
    rec_985 = json.loads(shards[f"papers/shards/{paper_pages.paper_shard_key('PMC0000985')}.json"])["papers"]["PMC0000985"]
    assert rec_985["authors"] == "Author One, Author Two, Author Three et al."
    assert "UNLISTED_ON_DISK" not in "\n".join(shards.values())

    # Symlinked entry dir listed in export["papers"] must fail loudly
    (real_papers / "PMC0000" / "PMC0000986").symlink_to(outside_entry / "PMC0000" / "PMC0000986")
    with pytest.raises(ValueError, match="symlink"):
        paper_pages.build_paper_shards(
            _listing_export(real_papers, "PMC0000986"),
            real_papers,
            github_repo="example-org/Agents4Bio",
            papers_meta={"by_paper": {}},
        )

    # Symlinked paper.yaml listed in export["papers"] must fail loudly
    sym_yaml_dir = real_papers / "PMC0000" / "PMC0000987"
    sym_yaml_dir.mkdir(parents=True, exist_ok=True)
    (sym_yaml_dir / "paper.yaml").symlink_to(outside_entry / "PMC0000" / "PMC0000986" / "paper.yaml")
    with pytest.raises(ValueError, match="symlink"):
        paper_pages.build_paper_shards(
            _listing_export(real_papers, "PMC0000987"),
            real_papers,
            github_repo="example-org/Agents4Bio",
            papers_meta={"by_paper": {}},
        )

    # Symlinked papers_root itself must raise ValueError
    sym_root = tmp_path / "sym_papers"
    sym_root.symlink_to(real_papers)
    with pytest.raises(ValueError, match="symlink"):
        paper_pages.build_paper_shards(
            export_ok,
            sym_root,
            github_repo="example-org/Agents4Bio",
            papers_meta={"by_paper": {}},
        )

    # Missing or unsafe entry_rel on a listed paper must fail loudly
    with pytest.raises(ValueError, match="entry_rel"):
        paper_pages.build_paper_shards(
            {"papers": [{"paper_id": "PMC0000985", "entry_rel": "papers/../outside"}], "excluded_entries": []},
            real_papers,
            github_repo="example-org/Agents4Bio",
            papers_meta={"by_paper": {}},
        )

    # Unreadable or non-mapping YAML on a listed paper is a data condition:
    # exclude it from shards and record (paper_id, file, reason) explicitly.
    bad_dir = _write_v03_entry(real_papers, "PMC0000988")
    (bad_dir / "paper.yaml").write_text(":\n  - [unclosed", encoding="utf-8")
    unreadable: list[dict[str, str]] = []
    bad_shards = paper_pages.build_paper_shards(
        _listing_export(real_papers, "PMC0000985", "PMC0000988"),
        real_papers,
        github_repo="example-org/Agents4Bio",
        papers_meta={"by_paper": {}},
        unreadable_out=unreadable,
    )
    assert paper_pages.shard_paper_ids(bad_shards) == {"PMC0000985"}
    assert json.loads(bad_shards["papers/shards/manifest.json"])["paper_count"] == 1
    assert unreadable == [{"paper_id": "PMC0000988", "file": "paper.yaml", "reason": "unreadable_yaml"}]

    (bad_dir / "paper.yaml").write_text("- not-a-mapping\n", encoding="utf-8")
    (bad_dir / "experiments.yaml").write_text("contexts: not-a-list\n", encoding="utf-8")
    unreadable_struct: list[dict[str, str]] = []
    struct_shards = paper_pages.build_paper_shards(
        _listing_export(real_papers, "PMC0000988"),
        real_papers,
        github_repo="example-org/Agents4Bio",
        papers_meta={"by_paper": {}},
        unreadable_out=unreadable_struct,
    )
    assert paper_pages.shard_paper_ids(struct_shards) == set()
    assert json.loads(struct_shards["papers/shards/manifest.json"])["paper_count"] == 0
    assert unreadable_struct == [
        {"paper_id": "PMC0000988", "file": "paper.yaml", "reason": "invalid_structure"},
        {"paper_id": "PMC0000988", "file": "experiments.yaml", "reason": "invalid_structure"},
    ]

    # Excluded entry (even with whitespace mismatch) must not be published even if listed
    _write_v03_entry(real_papers, "PMC0000941", extra_paper={"paper_id": "PMC00  00941"}, title="EXCLUDED_WHITESPACE")
    excl_export = {
        "papers": [{"paper_id": "PMC00 00941", "entry_rel": "papers/PMC0000/PMC0000941"}],
        "excluded_entries": [{"paper_id": "PMC00  00941", "folder": "papers/PMC0000/PMC0000941", "reason": "bad"}],
    }
    excl_shards = paper_pages.build_paper_shards(
        excl_export, real_papers, github_repo="example-org/Agents4Bio", papers_meta={"by_paper": {}}
    )
    assert json.loads(excl_shards["papers/shards/manifest.json"])["paper_count"] == 0


def test_validate_paper_shards_rejects_all_9_defect_classes(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    _write_v03_entry(papers_root, "PMC0000981")
    _write_v03_entry(papers_root, "PMC0000982", access_status="free_to_read_no_reuse", license_str="CC-BY-NC-4.0", quote_txt=None)
    exp_dir = tmp_path / "export"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    export = web_build.load_checked_export(exp_dir, REPO_ROOT)
    good = paper_pages.build_paper_shards(export, papers_root, github_repo="example-org/Agents4Bio", papers_meta={"by_paper": {}})

    k1 = f"papers/shards/{paper_pages.paper_shard_key('PMC0000981')}.json"
    k2 = f"papers/shards/{paper_pages.paper_shard_key('PMC0000982')}.json"
    assert k1 != k2

    def _edited(key: str, fn: Any) -> dict[str, str]:
        doc = json.loads(good[key])
        fn(doc)
        return {**good, key: json.dumps(doc)}

    rec2 = json.loads(good[k2])["papers"]["PMC0000982"]
    wrong_hex = "00" if paper_pages.paper_shard_key("PMC0000982") != "00" else "01"
    big_doc = {
        "v": 1,
        "papers": {
            "PMC0000981": {
                **json.loads(good[k1])["papers"]["PMC0000981"],
                "claims": [
                    {
                        "id": f"c{i}",
                        "sentence": "x" * 1000,
                        "direction": "increase",
                        "significance": "significant",
                        "claim_type": "quantitative_result",
                        "author_certainty": "demonstrated",
                        "qualifiers": None,
                        "context": "general",
                        "locator": None,
                        "stats": None,
                    }
                    for i in range(9000)
                ],
            }
        },
    }
    manifest = json.loads(good["papers/shards/manifest.json"])

    defects = {
        "extra_top_level_key": _edited(k1, lambda d: d.update({"debug": {"note": "x"}})),
        "extra_record_key": _edited(k1, lambda d: d["papers"]["PMC0000981"].update({"abstract": "ABSTRACT"})),
        "quote_key_in_claim": _edited(k2, lambda d: d["papers"]["PMC0000982"]["claims"][0].update({"quote": "SECRET"})),
        "wrong_shard": {
            **{k: v for k, v in good.items() if k != k2},
            f"papers/shards/{wrong_hex}.json": json.dumps({"v": 1, "papers": {"PMC0000982": rec2}}),
        },
        "bad_shard_name": {**good, "papers/shards/zz.json": json.dumps({"v": 1, "papers": {}})},
        "oversized_shard": {**good, k1: json.dumps(big_doc)},
        "manifest_count_disagrees": {
            **good,
            "papers/shards/manifest.json": json.dumps({**manifest, "paper_count": 99}),
        },
        "not_json": {**good, k1: "{not json"},
        "path_traversal": {**good, "papers/shards/../../robots.txt": "Disallow: /\n"},
    }

    for name, bad_out in defects.items():
        with pytest.raises(ValueError):
            paper_pages.validate_paper_shards(bad_out, export=export)

        # Verify build_first_slice also fails loudly when build_paper_shards returns defective shards
        mod = web_build._load_paper_pages_module(REPO_ROOT)
        monkeypatch.setattr(mod, "build_paper_shards", lambda *a, _out=bad_out, **k: dict(_out))
        with pytest.raises(ValueError):
            web_build.build_first_slice(exp_dir, tmp_path / f"dist_{name}", repo_root=REPO_ROOT, papers_root=papers_root)


def test_f1_missing_papers_no_dead_links_b04_manifest_and_f05_review_count(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    # Pick two PMCIDs that map to the same FNV-1a shard so paper_count (2) != shard_count (1) (b04)
    p1 = "PMC0000981"
    k = paper_pages.paper_shard_key(p1)
    p2 = next(f"PMC0000{i:03d}" for i in range(100, 999) if f"PMC0000{i:03d}" != p1 and paper_pages.paper_shard_key(f"PMC0000{i:03d}") == k)

    e1 = _write_v03_entry(papers_root, p1, contributor="fake_alice", title=f"Title {HOSTILE}")
    e2 = _write_v03_entry(papers_root, p2, contributor="fake_alice", title="Second paper same shard")
    assert validate_entry(e1, reg=reg) == []
    assert validate_entry(e2, reg=reg) == []

    exp_dir = tmp_path / "export"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)

    # b04: manifest paper_count == 2, shard_count == 1
    export = web_build.load_checked_export(exp_dir, REPO_ROOT)
    # f05: review count uses len(raw_reviews) even if a reviewer entry lacks a name string
    export["paper_reviews"] = {p1: {"reviews": [{"reviewer": "rev_a"}, {}], "claims_reviews_differ": 1}}
    shards = paper_pages.build_paper_shards(export, papers_root, github_repo="example-org/Agents4Bio", papers_meta={"by_paper": {}})
    manifest = json.loads(shards["papers/shards/manifest.json"])
    assert manifest["paper_count"] == 2
    assert manifest["shard_count"] == 1
    rec1 = json.loads(shards[f"papers/shards/{k}.json"])["papers"][p1]
    assert rec1["reviews"]["count"] == 2
    assert rec1["reviews"]["reviewers"] == ["rev_a"]

    # F1: when papers_root is missing, build succeeds with 0 shards and ZERO dead /paper/?id= links
    dist_no_papers = tmp_path / "dist_no_papers"
    web_build.build_first_slice(exp_dir, dist_no_papers, repo_root=REPO_ROOT, papers_root=tmp_path / "missing_dir")
    for html_path in dist_no_papers.rglob("*.html"):
        assert "paper/index.html?id=" not in html_path.read_text(encoding="utf-8")

    # B4 + F1: corrupt experiments.yaml on p2 excludes p2 from shards & viewer links and surfaces notice
    (e2 / "experiments.yaml").write_text("contexts: [unclosed\n", encoding="utf-8")
    dist_bad_exp = tmp_path / "dist_bad_exp"
    web_build.build_first_slice(exp_dir, dist_bad_exp, repo_root=REPO_ROOT, papers_root=papers_root)
    bad_manifest = json.loads((dist_bad_exp / "papers" / "shards" / "manifest.json").read_text(encoding="utf-8"))
    assert bad_manifest["paper_count"] == 1
    shard_p1 = json.loads((dist_bad_exp / "papers" / "shards" / f"{k}.json").read_text(encoding="utf-8"))["papers"]
    assert set(shard_p1) == {p1}
    for rel in ("papers/index.html", "live/index.html", "points/index.html", "contributors/fake_alice/index.html"):
        txt = (dist_bad_exp / rel).read_text(encoding="utf-8")
        assert "data-unreadable-metadata-notice" in txt
        assert f"{p2} (experiments.yaml)" in txt
        assert f"paper/index.html?id={p2}" not in txt
    assert f"paper/index.html?id={p1}" in (dist_bad_exp / "papers" / "index.html").read_text(encoding="utf-8")


def test_paper_viewer_js_node_f2_f4_o1_and_security(tmp_path: Path) -> None:
    papers_root = tmp_path / "papers"
    pid = "PMC0000971"
    _write_v03_entry(
        papers_root,
        pid,
        title=f"T {HOSTILE}",
        retracted=True,
        claim_type="hypothesis",
        author_certainty="speculated",
        qualifiers={"assay_level": "RNA-seq", "cell_population": "CD4+ T cells"},
        quote_txt=f"Q {HOSTILE}",
    )
    export = _listing_export(papers_root, pid)
    shards = paper_pages.build_paper_shards(
        export,
        papers_root,
        github_repo="example-org/Agents4Bio",
        papers_meta={"by_paper": {pid: {"depth": "Text + Figures"}}},
    )
    site_shards = {f"../{k}": v for k, v in shards.items()}

    same_shard_unknown = next(
        f"PMC{i}" for i in range(1, 5000) if f"PMC{i}" != pid and paper_pages.paper_shard_key(f"PMC{i}") == paper_pages.paper_shard_key(pid)
    )
    diff_shard_unknown = next(
        f"PMC{i}" for i in range(1, 5000) if paper_pages.paper_shard_key(f"PMC{i}") != paper_pages.paper_shard_key(pid)
    )

    # Hand-written shard with quote injected + hostile URLs + __proto__
    hand_shard = json.dumps(
        {
            "v": 1,
            "papers": {
                "PMC1": {
                    "paper_id": "PMC1",
                    "title": "<b>t</b>",
                    "epmc_url": "javascript:alert(1)//https://europepmc.org/",
                    "github_url": "https://github.com.evil.example/x",
                    "retracted": False,
                    "access_status": "free_to_read_no_reuse",
                    "claims": [
                        {
                            "id": "c1",
                            "sentence": "<script>alert(8)</script>",
                            "direction": "decrease",
                            "significance": "significant",
                            "claim_type": "quantitative_result",
                            "author_certainty": "suggested",
                            "qualifiers": "threshold: 1.5",
                            "context": "human",
                            "locator": "Fig 1",
                            "stats": "p = 0.01",
                            "quote": "SHOULD_NOT_RENDER",
                        }
                    ],
                }
            },
        }
    )

    runs = [
        {"search": f"?id={pid}", "shards": site_shards, "actions": [["filter", "speculated"], ["filter", ""], ["copy", None]]},
        {"search": f"?id={same_shard_unknown}", "shards": site_shards, "actions": []},
        {"search": f"?id={diff_shard_unknown}", "shards": site_shards, "actions": []},
        {"search": f"?id={pid}", "shards": site_shards, "fetch_mode": "500", "actions": []},
        {"search": "?id=../../etc/passwd", "shards": site_shards, "actions": []},
        {"search": "?id=PMC1", "shards": {f"../papers/shards/{paper_pages.paper_shard_key('PMC1')}.json": hand_shard}, "actions": []},
    ]

    for use_te in (True, False):
        res = _run_viewer_js(tmp_path, runs, textencoder=use_te)
        for r in res:
            assert r["violations"] == []
            assert r["touched"] == []
            assert not r["proto_changed"]
            assert r["polluted"] == []

        # Run 0: valid retracted paper with F2 fields, claim-first layout, collapsed details, no unreviewed/unverified noise
        r0 = res[0]
        assert r0["fetched"] == [f"../papers/shards/{paper_pages.paper_shard_key(pid)}.json"]
        txt0 = r0["final"]["text"]
        assert "Retracted paper:" in txt0
        assert "x Retracted" in txt0
        assert not r0["final"]["hasReviewsBox"]
        assert "Declared, not yet reviewed" not in txt0
        assert "not yet verified" not in txt0
        assert len(r0["final"]["claims"]) == 1
        c0 = r0["final"]["claims"][0]
        assert c0["firstChildTag"] == "P"
        assert c0["firstChildClass"] == "paper-viewer-sentence"
        assert [p["cls"] for p in c0["headPills"]] == ["direction-pill dir-increase"]
        assert "Results \u00b7 Table 1" in (c0["summaryText"] or "")
        assert "Europe PMC" in (c0["summaryText"] or "")
        assert c0["hasDetails"] is True
        assert c0["detailsSummaryText"] == "Evidence & details"
        assert "speculated" in c0["detailsText"]
        assert "hypothesis" in c0["detailsText"]
        assert "measured as: RNA-seq" in c0["detailsText"]
        assert "Location: Results" in c0["detailsText"]
        assert [b["text"] for b in r0["results"][1]["actionButtons"]] == [
            "Copy share link",
            "View on Claims map",
            "Europe PMC",
            "Source YAML on GitHub",
        ]
        assert [b["cls"] for b in r0["results"][1]["actionButtons"]] == [
            "btn-secondary-sm",
            "btn-primary",
            "btn-secondary-sm",
            "btn-secondary-sm",
        ]
        assert r0["final"]["quotes"] == []
        assert "FAKE open" not in txt0
        assert "direction-pill dir-increase" in r0["final"]["dirClasses"]
        assert all("status-passed" not in c and "status-refused" not in c for c in r0["final"]["dirClasses"])
        assert f"https://europepmc.org/article/PMC/{pid}" in r0["final"]["links"]
        assert r0["results"][0]["count"] == "1 of 1 claim"
        assert r0["results"][2]["copied"] == [f"https://agents4bio.com/paper/?id={pid}"]

        # Runs 1 & 2 (F4): unknown PMCID reads "Paper not found." whether shard exists or 404
        assert "Paper not found." in res[1]["final"]["text"]
        assert "Paper not found." in res[2]["final"]["text"]

        # Run 3: HTTP 500 still reads "Unable to load paper record."
        assert "Unable to load paper record." in res[3]["final"]["text"]

        # Run 4: hostile id fetches nothing and shows notice
        assert res[4]["fetched"] == []
        assert "No valid paper ID selected." in res[4]["final"]["text"]

        # Run 5: hostile shard never renders quote or evil URLs
        r5 = res[5]
        assert r5["final"]["quotes"] == []
        assert "SHOULD_NOT_RENDER" not in r5["final"]["text"]
        assert "direction-pill dir-decrease" in r5["final"]["dirClasses"]
        for href in r5["final"]["links"]:
            assert not href.startswith(("javascript:", "https://github.com.evil.example"))
        assert html_lib.escape("<script>alert(8)</script>") not in r5["final"]["text"]  # textContent is unescaped raw text in DOM


def test_validate_paper_shards_refuses_q02_x06_x07_x09(tmp_path: Path) -> None:
    """Explicit unit tests for q02 (quote key), x06 (outside export), x07 (excluded), and x09 (escaping entry_rel)."""
    papers_root = tmp_path / "papers"
    _write_v03_entry(papers_root, "PMC0000991")
    export = _listing_export(papers_root, "PMC0000991")
    good = paper_pages.build_paper_shards(
        export,
        papers_root,
        github_repo="example-org/Agents4Bio",
        papers_meta={"by_paper": {}},
    )
    shard_key = f"papers/shards/{paper_pages.paper_shard_key('PMC0000991')}.json"
    base_doc = json.loads(good[shard_key])
    base_rec = base_doc["papers"]["PMC0000991"]

    # q02: a shard claim containing a planted "quote" key must be refused
    q02_doc = json.loads(good[shard_key])
    q02_doc["papers"]["PMC0000991"]["claims"][0]["quote"] = "PLANTED_QUOTE"
    with pytest.raises(ValueError, match="forbidden 'quote' key"):
        paper_pages.validate_paper_shards({**good, shard_key: json.dumps(q02_doc)}, export=export)

    # x06: a shard record whose paper_id is outside export["papers"] must be refused
    x06_pid = "PMC0000992"
    x06_key = f"papers/shards/{paper_pages.paper_shard_key(x06_pid)}.json"
    x06_rec = {**base_rec, "paper_id": x06_pid, "entry_rel": f"papers/PMC0000/{x06_pid}"}
    x06_manifest = json.dumps({"v": 1, "hash": "fnv1a_256", "paper_count": 1, "shard_count": 1})
    with pytest.raises(ValueError, match="not in export allow-list"):
        paper_pages.validate_paper_shards(
            {"papers/shards/manifest.json": x06_manifest, x06_key: json.dumps({"v": 1, "papers": {x06_pid: x06_rec}})},
            export=export,
        )

    # x07: a shard record whose paper_id is in excluded_entries must be refused
    excl_export = {
        **export,
        "excluded_entries": [{"paper_id": "PMC0000991", "folder": "papers/PMC0000/PMC0000991", "reason": "excluded"}],
    }
    with pytest.raises(ValueError, match="excluded paper"):
        paper_pages.validate_paper_shards(good, export=excl_export)

    # x09: a paper whose entry_rel escapes papers_root (e.g., ../escape) must be refused
    x09_doc = json.loads(good[shard_key])
    x09_doc["papers"]["PMC0000991"]["entry_rel"] = "../escape"
    with pytest.raises(ValueError, match="entry_rel"):
        paper_pages.validate_paper_shards({**good, shard_key: json.dumps(x09_doc)}, export=export)
    with pytest.raises(ValueError, match="entry_rel"):
        paper_pages.build_paper_shards(
            {"papers": [{"paper_id": "PMC0000991", "entry_rel": "../escape"}], "excluded_entries": []},
            papers_root,
            github_repo="example-org/Agents4Bio",
            papers_meta={"by_paper": {}},
        )


def test_paper_viewer_polish_reviews_verification_details_and_button_css(tmp_path: Path) -> None:
    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    m_btn = re.search(
        r"\.paper-viewer-actions\s+\.btn-primary,[^{]+\{([^}]+)\}",
        site_css,
        flags=re.S,
    )
    assert m_btn is not None
    btn_block = m_btn.group(1)
    for prop in (
        "box-sizing: border-box;",
        "min-height: 34px;",
        "font-family: inherit;",
        "font-size: var(--text-sm);",
        "line-height: 1.1;",
        "text-decoration: none;",
    ):
        assert prop in btn_block
    assert ".hero-opening-home .join-command-bar .btn-primary" in site_css

    def _shard_for(pid: str, reviews: Any, claims: list[dict[str, Any]]) -> dict[str, str]:
        doc = {
            "v": 1,
            "papers": {
                pid: {
                    "paper_id": pid,
                    "title": f"Study {pid}",
                    "epmc_url": f"https://europepmc.org/article/PMC/{pid}",
                    "github_url": f"https://github.com/example-org/Agents4Bio/tree/main/papers/{pid[:7]}/{pid}",
                    "retracted": False,
                    "reviews": reviews,
                    "claims": claims,
                }
            },
        }
        return {f"../papers/shards/{paper_pages.paper_shard_key(pid)}.json": json.dumps(doc)}

    claims = [
        {
            "id": "PMC701.c01",
            "sentence": "GENE_A increases PATHWAY_X",
            "direction": "increase",
            "significance": "significant",
            "claim_type": "quantitative_result",
            "author_certainty": "demonstrated",
            "verification_status": "unverified",
            "qualifiers": "measured as: RNA-seq",
            "context": "human · brain",
            "locator": "Results · Fig 1A",
            "stats": "p = 0.001",
        },
        {
            "id": "PMC701.c02",
            "sentence": "GENE_B decreases PATHWAY_Y",
            "direction": "decrease",
            "significance": "significant",
            "claim_type": "qualitative_result",
            "author_certainty": "suggested",
            "verification_status": "reader_verified",
            "qualifiers": None,
            "context": "mouse · liver",
            "locator": "Results · Fig 2B",
            "stats": None,
        },
        {
            "id": "PMC701.c03",
            "sentence": "GENE_C has no effect on PATHWAY_Z",
            "direction": "null",
            "significance": "not_reported",
            "claim_type": "hypothesis",
            "author_certainty": "speculated",
            "verification_status": "machine_verified",
            "qualifiers": None,
            "context": "cell line",
            "locator": None,
            "stats": None,
        },
        {
            "id": "PMC701.c04",
            "sentence": "GENE_D binds PROTEIN_W",
            "direction": "present",
            "significance": "significant",
            "claim_type": "quantitative_result",
            "author_certainty": "demonstrated",
            "verification_status": "disputed",
            "qualifiers": None,
            "context": "human · kidney",
            "locator": "Results · Table 2",
            "stats": "FC = 3.1",
        },
    ]

    runs = [
        {
            "search": "?id=PMC701",
            "shards": _shard_for("PMC701", {"count": 0, "claims_reviews_differ": 0, "reviewers": []}, claims),
            "actions": [
                ["filter", "mouse"],
                ["filter", "reader verified"],
                ["filter", "pmc701.c04"],
                ["filter", ""],
            ],
        },
        {
            "search": "?id=PMC702",
            "shards": _shard_for("PMC702", {"count": 2, "claims_reviews_differ": 1, "reviewers": ["alice", "bob"]}, claims[:1]),
            "actions": [],
        },
    ]

    res = _run_viewer_js(tmp_path, runs, textencoder=True)
    r0, r1 = res[0], res[1]
    assert not r0["final"]["hasReviewsBox"]
    assert "Declared, not yet reviewed" not in r0["final"]["text"]
    assert "not yet verified" not in r0["final"]["text"]

    c_unver, c_reader, c_machine, c_disputed = r0["final"]["claims"]
    for c in (c_unver, c_reader, c_machine, c_disputed):
        assert c["firstChildTag"] == "P"
        assert c["firstChildClass"] == "paper-viewer-sentence"
        assert c["hasDetails"] is True
        assert c["detailsSummaryText"] == "Evidence & details"

    assert [p["text"] for p in c_unver["headPills"]] == ["+ increase"]
    assert "Verification:" not in c_unver["detailsText"]
    assert "Context: human · brain" in c_unver["detailsText"]
    assert "Qualifiers: measured as: RNA-seq" in c_unver["detailsText"]
    assert "Claim ID: PMC701.c01" in c_unver["detailsText"]
    assert "Claim type: quantitative result" in c_unver["detailsText"]
    assert "Author certainty: demonstrated" in c_unver["detailsText"]
    assert "Significance: significant" in c_unver["detailsText"]

    assert [p["text"] for p in c_reader["headPills"]] == ["- decrease", "reader verified"]
    assert c_reader["headPills"][1]["cls"] == "status-pill status-passed"
    assert "Verification: reader verified" in c_reader["detailsText"]

    assert [p["text"] for p in c_machine["headPills"]] == ["0 no change", "machine verified"]
    assert c_machine["headPills"][1]["cls"] == "status-pill status-passed"
    assert "Verification: machine verified" in c_machine["detailsText"]
    assert "Significance:" not in c_machine["detailsText"]

    assert [p["text"] for p in c_disputed["headPills"]] == ["present", "disputed"]
    assert c_disputed["headPills"][1]["cls"] == "status-pill status-refused"
    assert "Verification: disputed" in c_disputed["detailsText"]

    # Search matches collapsed <details> fields seamlessly
    assert r0["results"][0]["count"] == "1 of 4 claims"
    assert [c["hidden"] for c in r0["results"][0]["claims"]] == [True, False, True, True]
    assert r0["results"][1]["count"] == "1 of 4 claims"
    assert [c["hidden"] for c in r0["results"][1]["claims"]] == [True, False, True, True]
    assert r0["results"][2]["count"] == "1 of 4 claims"
    assert [c["hidden"] for c in r0["results"][2]["claims"]] == [True, True, True, False]
    assert r0["results"][3]["count"] == "4 of 4 claims"

    # Reviews box appears when count > 0
    assert r1["final"]["hasReviewsBox"] is True
    assert "2 counted reviews by alice, bob" in (r1["final"]["reviewsText"] or "")
    assert "Reviews differ on 1 claim" in (r1["final"]["reviewsText"] or "")
