"""direction: absent. A descriptive relation the authors looked for and report as not there.

Before this direction, "BDNF was not found in T cell subsets" had no way into an entry: expressed_in took only
present, and the effect nulls (no_effect_on, not_associated_with) need a comparison and say "no change", not
"not there". absent is allowed only with expressed_in, binds, component_of and localizes_to. marker_of keeps
present alone, because a marker defined by its absence is written as expressed_in with direction absent."""

from __future__ import annotations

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
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(REPO_ROOT))

from a4b import blind_pass, site  # noqa: E402
from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry_docs  # noqa: E402
from ot_synth_fixture import HUMAN, SYNTH_DISEASE, SYNTH_GENE_A, patch_registry_load, with_synth_ot_registry  # noqa: E402
import web.build as web_build  # noqa: E402
import web.gamification as web_gami  # noqa: E402
import web.map_network as map_network  # noqa: E402
import web.paper_pages as paper_pages  # noqa: E402

V03_ENTRY = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.3" / "papers" / "PMC0000" / "PMC0000003"
ABSENT_PREDICATES = ("expressed_in", "binds", "component_of", "localizes_to")


def _entry() -> dict[str, Any]:
    return {name: yaml.safe_load((V03_ENTRY / f"{name}.yaml").read_text(encoding="utf-8"))
            for name in ("paper", "experiments", "claims")}


def _absent_claim(predicate: str = "expressed_in", direction: str = "absent") -> dict[str, Any]:
    """A fixture absence: FAKE_GENE_1 protein looked for in fixture T cells and not detected."""
    return {
        "claim_id": "K152.abs01",
        "subject": {"kind": "protein", "label": "FAKE_GENE_1"},
        "predicate": predicate,
        "object": {"kind": "cell_type", "label": "fixture T cells"},
        "direction": direction,
        "context_id": "ctx_cohort",
        "significance": "not_tested",
        "claim_type": "qualitative_result",
        "asserted_strength": "descriptive",
        "author_certainty": "demonstrated",
        "backed_by": ["K152.e01"],
        "rests_on": "text",
        "locator": {"section": "Results", "quote": "FAKE_GENE_1 RNA was higher in fixture disease A donors than in "
                                                   "fixture healthy donors."},
    }


def _with(claim: dict[str, Any]) -> list[str]:
    entry = _entry()
    entry["claims"]["claims"].append(claim)
    return validate_entry_docs(entry, skip_registry=True)


def test_fixture_entry_is_valid_before_any_change() -> None:
    assert validate_entry_docs(_entry(), skip_registry=True) == []


@pytest.mark.parametrize("predicate", ABSENT_PREDICATES)
def test_absent_is_accepted_on_the_four_descriptive_predicates(predicate: str) -> None:
    assert _with(_absent_claim(predicate)) == []


def test_present_still_accepted_on_expressed_in() -> None:
    assert _with(_absent_claim("expressed_in", "present")) == []


def test_marker_of_refuses_absent_and_points_to_expressed_in() -> None:
    errs = _with(_absent_claim("marker_of"))
    assert any("marker_of takes direction present" in e and "expressed_in with direction absent" in e for e in errs), errs


@pytest.mark.parametrize(
    "predicate",
    ["modifies", "occurs_in", "differs_between", "under_selection_in", "gained_in", "lost_in", "precedes"],
)
def test_absent_is_refused_outside_the_four_predicates(predicate: str) -> None:
    errs = _with(_absent_claim(predicate))
    assert any("direction absent is written only with expressed_in, binds, component_of or localizes_to" in e
               for e in errs), errs


@pytest.mark.parametrize("predicate", ["increases", "decreases", "no_effect_on", "not_associated_with"])
def test_effect_and_association_predicates_refuse_absent(predicate: str) -> None:
    claim = _absent_claim(predicate)
    claim["subject"] = {"action": "treatment", "entity": {"kind": "chemical", "label": "fixture drug A"}}
    claim["comparison"] = {"type": "two_group", "comparator": {"label": "untreated"}}
    errs = _with(claim)
    assert errs and all(".direction" in e or ".predicate" in e for e in errs), errs


def test_every_schema_direction_has_site_text_glyph_viewer_pill_and_blind_pass_alias() -> None:
    """A direction the schema accepts and the site cannot name stops the site build (site.plain raises)."""
    schema = json.loads((REPO_ROOT / "schema" / "v0.3" / "claims.schema.json").read_text(encoding="utf-8"))
    directions = set(schema["$defs"]["direction"]["enum"])
    assert "absent" in directions
    assert directions <= set(site.DIRECTIONS)
    assert set(site.ABSENT_PHRASES) == set(ABSENT_PREDICATES)
    assert "absent" in site.DIRECTION_GLYPHS
    assert "case 'absent':" in (REPO_ROOT / "web" / "assets" / "paper_viewer.js").read_text(encoding="utf-8")
    assert blind_pass._norm_direction("absent", "expressed_in") == "absent"
    assert blind_pass._norm_direction("not_detected", "expressed_in") == "absent"


def _site_claim(**kw: Any) -> dict[str, Any]:
    claim = {"subject": {"type": "protein", "id": "UNRESOLVED:FAKE_GENE_1"}, "predicate": "expressed_in",
             "object": {"type": "cell_type", "id": "UNRESOLVED:fixture T cells"}, "direction": "absent",
             "claim_type": "qualitative_result", "asserted_strength": "descriptive",
             "author_certainty": "demonstrated", "qualifiers": {}}
    claim.update(kw)
    return claim


class _NoRegistry:
    def get(self, _: str) -> None:
        return None


@pytest.mark.parametrize(
    "predicate, phrase",
    [("expressed_in", "is not expressed in"), ("binds", "does not bind"),
     ("component_of", "is not a component of"), ("localizes_to", "is not found in")],
)
def test_site_reads_an_absence_as_the_negated_relation(predicate: str, phrase: str) -> None:
    text, _ = site.claim_sentence(_NoRegistry(), _site_claim(predicate=predicate))
    assert text == f"FAKE_GENE_1 {phrase} fixture T cells.", text


def test_site_never_reads_an_absence_as_presence() -> None:
    text, _ = site.claim_sentence(_NoRegistry(), _site_claim())
    assert "is expressed in" not in text
    present, _ = site.claim_sentence(_NoRegistry(), _site_claim(direction="present"))
    assert present == "FAKE_GENE_1 is expressed in fixture T cells."


def test_site_with_a_perturbation_subject_records_the_object_as_absent() -> None:
    claim = _site_claim(subject={"type": "perturbation", "kind": "knockout", "target": "UNRESOLVED:FAKE_GENE_2"},
                        object={"type": "protein", "id": "UNRESOLVED:FAKE_GENE_1"})
    text, _ = site.claim_sentence(_NoRegistry(), claim)
    assert text == "With knockout of FAKE_GENE_2, the paper records FAKE_GENE_1 as absent."


def _two_paper_export(dir_a: str, dir_b: str) -> dict[str, Any]:
    return {
        "contributors": {"contributors": []},
        "claims_map": {
            "nodes": [
                {"id": "g1", "label": "FAKE_GENE_1"},
                {"id": "c1", "label": "fixture T cells"},
            ],
            "links": [
                {
                    "key": "L_DESC",
                    "source": "g1",
                    "target": "c1",
                    "predicate_family_label": "is expressed in",
                    "directions": sorted({dir_a, dir_b}),
                    "directions_agree": dir_a == dir_b,
                    "status": "edge",
                    "independence_rule": "different_datasets",
                    "n_papers": 2,
                    "n_claims": 2,
                    "papers": [
                        {"paper_id": "PMC1000001", "claims": [{"claim_id": "c1", "direction": dir_a}]},
                        {"paper_id": "PMC1000002", "claims": [{"claim_id": "c2", "direction": dir_b}]},
                    ],
                }
            ],
        },
    }


@pytest.mark.parametrize(
    ("dir_a", "dir_b", "expected_tension", "expected_corroborated"),
    [
        ("present", "absent", 1, 0),
        ("absent", "present", 1, 0),
        ("present", "present", 0, 1),
        ("absent", "absent", 0, 1),
    ],
)
def test_gamification_cross_paper_opposition_for_present_and_absent(
    dir_a: str, dir_b: str, expected_tension: int, expected_corroborated: int
) -> None:
    g = web_gami.compute_cross_paper_insights(_two_paper_export(dir_a, dir_b))["global"]
    assert g["tension_count"] == expected_tension
    assert g["corroborated_count"] == expected_corroborated


def test_absent_map_network_code_js_meta_and_build_summary() -> None:
    assert map_network._direction_code({"directions_agree": True, "directions": ["absent"]}) == 4
    assert map_network._direction_code({"directions_agree": True, "directions": ["null"]}) == 2

    js_src = (REPO_ROOT / "web" / "assets" / "map_network.js").read_text(encoding="utf-8")
    m = re.search(r"var\s+DIR_META\s*=\s*\[(.*?)\];", js_src, flags=re.DOTALL)
    assert m is not None, "DIR_META not found in map_network.js"
    entries = re.findall(r"\{[^}]*\}", m.group(1))
    assert len(entries) > 4
    assert "absent" in entries[4]
    assert "no change" not in entries[4]

    cm = {
        "counts": {"links": 1, "nodes": 2, "edge": 0, "claim": 1, "left_out": 0},
        "authors": "Fixture build",
        "independence_rules": {"different_datasets": "different datasets"},
        "nodes": [
            {
                "id": "g1",
                "kind": "gene",
                "kind_label": "gene",
                "key": "UNRESOLVED:FAKE_GENE_1",
                "label": "FAKE_GENE_1",
                "has_registry_id": False,
                "n_papers": 1,
                "n_claims": 1,
            },
            {
                "id": "c1",
                "kind": "cell_type",
                "kind_label": "cell type",
                "key": "UNRESOLVED:fixture T cells",
                "label": "fixture T cells",
                "has_registry_id": False,
                "n_papers": 1,
                "n_claims": 1,
            },
        ],
        "links": [
            {
                "key": "L_ABSENT",
                "source": "g1",
                "target": "c1",
                "predicate_family": "expressed_in",
                "predicate_family_label": "is expressed in",
                "directed": True,
                "directions": ["absent"],
                "directions_agree": True,
                "status": "claim",
                "independence_rule": "different_datasets",
                "context": {},
                "n_papers": 1,
                "n_claims": 1,
                "papers": [
                    {
                        "paper_id": "PMC1000001",
                        "year": 2024,
                        "dataset_ids": [],
                        "claims": [
                            {
                                "claim_id": "K152.abs01",
                                "predicate_label": "is expressed in",
                                "direction_label": "absent",
                                "significance_label": "not tested",
                            }
                        ],
                    }
                ],
            }
        ],
        "left_out": [],
    }
    payload = map_network.build_map_network_payload(cm)
    assert payload["links"][0][4] == 4
    map_network.validate_map_network_payload(payload)

    body_html = web_build._render_claims_map_body(
        {"counts": {"papers_in_export": 1}, "claims_map": cm, "observed_disease_edges": []}
    )
    assert '<span class="muted">&#8709; absent</span>' in body_html
    assert "0 no change" not in body_html


def test_validate_map_network_payload_accepts_dir_code_4_and_rejects_5() -> None:
    payload = {
        "v": 1,
        "meta": {"total_nodes": 2, "shown_nodes": 2, "total_links": 1, "shown_links": 1,
                 "edges_2plus": 0, "components": 1, "multi_paper_nodes": 0, "truncated": False},
        "nodes": [
            [0, "FAKE_GENE_1", "gene", "UNRESOLVED:FAKE_GENE_1", 0, 1, 1, 1, 0, 0.0, 0.0],
            [1, "fixture T cells", "cell type", "UNRESOLVED:fixture T cells", 0, 1, 1, 1, 0, 10.0, 0.0],
        ],
        "links": [[0, 1, 0, 1, 4, 1, 1, 1, "is expressed in", "datasets", ["PMC1000001"]]],
        "papers": [["PMC1000001", [0, 1]]],
    }
    map_network.validate_map_network_payload(payload)

    bad = json.loads(json.dumps(payload))
    bad["links"][0][4] = 5
    with pytest.raises(ValueError, match="direction code must be 0..4"):
        map_network.validate_map_network_payload(bad)


def test_export_and_build_first_slice_with_agreeing_absent_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    patch_registry_load(monkeypatch)

    ot_fixture = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
    tables = tmp_path / "tables"
    views = tmp_path / "views"
    build_open_targets_tables(ot_fixture, tables)
    compile_edge_views(tables, views, combine=["open_core", "share_alike"])
    reg = with_synth_ot_registry(Registry.load(REPO_ROOT))

    papers_root = tmp_path / "papers"
    for pid, ds_id, suffix in (("PMC9900201", "DS_ABS_1", "1"), ("PMC9900202", "DS_ABS_2", "2")):
        pdir = papers_root / pid[:7] / pid
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "paper.yaml").write_text(
            yaml.safe_dump(
                {
                    "schema_version": "0.3",
                    "registry_version": "2026.12.ensembl-verified-v0.2",
                    "paper_id": pid,
                    "kind": "research",
                    "pmcid": pid,
                    "title": f"Fixture absent study {suffix}",
                    "year": 2026,
                    "journal": "Fixture Journal",
                    "access_status": "open_access_reuse",
                    "license": "CC-BY-4.0",
                    "retracted": False,
                    "provenance": {"contributor": "fixture_curator", "agent": "a4b", "model": "none"},
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        (pdir / "experiments.yaml").write_text(
            yaml.safe_dump(
                {
                    "schema_version": "0.3",
                    "paper_id": pid,
                    "models": [],
                    "contexts": [
                        {
                            "context_id": "ctx1",
                            "taxon": HUMAN,
                            "anatomy": [{"kind": "anatomy", "label": "fixture tissue"}],
                            "cell_type": [],
                            "model_system": "human_in_vivo",
                            "sex": "not_reported",
                            "age_or_stage": "not_reported",
                            "disease_state": {"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"},
                        }
                    ],
                    "experiments": [
                        {
                            "experiment_id": f"{pid}.e01",
                            "locator": "Figure 1",
                            "assay": "UNRESOLVED:fixture assay",
                            "design": "cross_sectional",
                            "context_id": "ctx1",
                            "reported_n": 10,
                            "reported_unit": "donor",
                            "data_availability": {"kind": "deposited_accession", "accession_or_file": ds_id},
                        }
                    ],
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        (pdir / "claims.yaml").write_text(
            yaml.safe_dump(
                {
                    "schema_version": "0.3",
                    "paper_id": pid,
                    "claims": [
                        {
                            "claim_id": f"{pid}.c01",
                            "subject": {"kind": "protein", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"},
                            "predicate": "localizes_to",
                            "object": {"kind": "cellular_component", "label": "fixture nucleus"},
                            "direction": "absent",
                            "context_id": "ctx1",
                            "significance": "not_tested",
                            "claim_type": "qualitative_result",
                            "asserted_strength": "descriptive",
                            "author_certainty": "demonstrated",
                            "backed_by": [f"{pid}.e01"],
                            "rests_on": "text",
                            "locator": {
                                "section": "Results",
                                "figure_or_table": "Figure 1",
                                "quote": "SYNTH_GENE_A was not detected in fixture nucleus.",
                            },
                        }
                    ],
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

    exp_dir = tmp_path / "export"
    site.export_site_data([SYNTH_DISEASE], papers_root, views, exp_dir, include_share_alike=False, reg=reg)
    dist_dir = tmp_path / "dist"
    web_build.build_first_slice(
        exp_dir,
        dist_dir,
        repo_root=REPO_ROOT,
        papers_root=papers_root,
        site_url="https://agents4bio.com",
    )

    graph = json.loads((dist_dir / "map" / "graph.json").read_text(encoding="utf-8"))
    assert any(lk[4] == 4 and lk[5] == 1 for lk in graph["links"]), graph["links"]

    links_json = json.loads((dist_dir / "map" / "links.json").read_text(encoding="utf-8"))
    absent_rows = [row for row in links_json["links"] if row["d"] == "absent"]
    assert absent_rows and absent_rows[0]["da"] == 1 and absent_rows[0]["st"] == "edge"

    shard_key = paper_pages.paper_shard_key("PMC9900201")
    shard = json.loads((dist_dir / "papers" / "shards" / f"{shard_key}.json").read_text(encoding="utf-8"))
    sentence = shard["papers"]["PMC9900201"]["claims"][0]["sentence"]
    assert sentence == "SYNTH_GENE_A is not found in fixture nucleus"
    assert "localizes to" not in sentence


@pytest.mark.parametrize(
    ("predicate", "negated", "affirmative"),
    [
        ("expressed_in", "is not expressed in", "is expressed in"),
        ("binds", "does not bind", " binds "),
        ("component_of", "is not a component of", "is a component of"),
        ("localizes_to", "is not found in", "localizes to"),
    ],
)
def test_paper_pages_format_claim_sentence_negates_absent(
    predicate: str, negated: str, affirmative: str
) -> None:
    claim = {
        "subject": {"kind": "protein", "label": "FAKE_GENE_1"},
        "predicate": predicate,
        "object": {"kind": "cell_type", "label": "fixture T cells"},
        "direction": "absent",
    }
    sent = paper_pages._format_claim_sentence(claim)
    assert sent == f"FAKE_GENE_1 {negated} fixture T cells"
    assert affirmative not in f" {sent} "


def test_paper_pages_format_claim_sentence_absent_perturbation_subject() -> None:
    raw_pert = {
        "subject": {"action": "knockout", "entity": {"kind": "gene", "label": "FAKE_GENE_2"}},
        "predicate": "expressed_in",
        "object": {"kind": "protein", "label": "FAKE_GENE_1"},
        "direction": "absent",
    }
    norm_pert = {
        "subject": {"type": "perturbation", "kind": "knockout", "target": "UNRESOLVED:FAKE_GENE_2"},
        "predicate": "expressed_in",
        "object": {"kind": "protein", "label": "FAKE_GENE_1"},
        "direction": "absent",
    }
    for claim in (raw_pert, norm_pert):
        sent = paper_pages._format_claim_sentence(claim)
        assert sent == "With knockout of FAKE_GENE_2, the paper records FAKE_GENE_1 as absent"
        assert "is expressed in" not in sent


def test_app_js_formats_absent_with_empty_set_glyph_in_node(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    if node_bin is None:
        candidate = Path(sys.executable).resolve().parents[2] / "a4b_node" / "bin" / "node"
        if candidate.is_file():
            node_bin = str(candidate)
    if node_bin is None:
        pytest.skip("Node.js binary not installed on this runner")

    links_payload = {
        "links": [
            {
                "s": "FAKE_GENE_1",
                "sk": "gene",
                "t": "fixture T cells",
                "tk": "cell type",
                "p": "is expressed in",
                "dir": 1,
                "st": "edge",
                "u": 0,
                "da": 1,
                "d": "absent",
                "np": 2,
                "nc": 2,
                "ctx": "human",
                "var": "",
                "rule": "different_datasets",
                "papers": [{"id": "PMC9900201", "y": 2026, "ds": ["DS_1"], "more_ds": 0, "c": [], "more_c": 0}],
                "more_p": 0,
            }
        ]
    }
    harness = r"""
const fs = require('fs');
const vm = require('vm');
const appPath = process.argv[2];
const linksJson = process.argv[3];
const code = fs.readFileSync(appPath, 'utf8');

class El {
  constructor(tag) {
    this.tagName = String(tag || 'div').toUpperCase();
    this.className = '';
    this.attrs = {};
    this.children = [];
    this.style = {};
    this.listeners = {};
    this.hidden = false;
    this.value = '';
    this._text = '';
    this.tBodies = [];
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  appendChild(c) { this.children.push(c); return c; }
  removeChild(c) { this.children = this.children.filter(x => x !== c); }
  get firstChild() { return this.children[0] || null; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  fire(ev) { (this.listeners[ev] || []).forEach(fn => fn({ target: this })); }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
  set textContent(v) { this._text = String(v); this.children = []; }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const m = /^\[([^\]]+)\]$/.exec(sel);
    if (!m) return [];
    const attr = m[1];
    const out = [];
    const walk = (n) => {
      if (n.getAttribute && n.getAttribute(attr) !== null) out.push(n);
      (n.children || []).forEach(walk);
    };
    this.children.forEach(walk);
    return out;
  }
}

const cmapRoot = new El('div');
cmapRoot.setAttribute('data-claims-map', '');
cmapRoot.setAttribute('data-links-src', 'links.json');
const cmapEmpty = new El('div'); cmapEmpty.setAttribute('data-cmap-empty', '');
const cmapDyn = new El('div'); cmapDyn.setAttribute('data-cmap-dynamic', '');
cmapRoot.appendChild(cmapEmpty);
cmapRoot.appendChild(cmapDyn);

const filterInput = new El('input');
const countEl = new El('div');

const document = {
  documentElement: { setAttribute: () => {}, getAttribute: () => null, dataset: {} },
  createElement: (tag) => new El(tag),
  createTextNode: (t) => { const n = new El('#text'); n._text = String(t); return n; },
  getElementById: (id) => (id === 'claims-map-filter' ? filterInput : (id === 'claims-map-count' ? countEl : null)),
  querySelector: (sel) => (sel === '[data-claims-map]' ? cmapRoot : null),
  querySelectorAll: () => [],
  addEventListener: () => {}
};

const sandbox = {
  window: { matchMedia: () => ({ matches: false }), addEventListener: () => {}, location: { search: '', hash: '' } },
  document,
  fetch: () => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(JSON.parse(linksJson)) }),
  setTimeout: (fn) => fn(),
  clearTimeout: () => {},
  URLSearchParams,
  console
};
sandbox.location = sandbox.window.location;
vm.runInNewContext(code, sandbox);

setImmediate(async () => {
  filterInput.value = '\u2205 absent';
  filterInput.fire('input');
  for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r));
  const summaries = cmapDyn.children
    .filter(c => c.tagName === 'DETAILS')
    .map(d => (d.children.find(c => c.tagName === 'SUMMARY') || { textContent: '' }).textContent);
  process.stdout.write(JSON.stringify({ summaries, hidden: cmapDyn.hidden }));
});
"""
    harness_path = tmp_path / "app_absent_harness.js"
    harness_path.write_text(harness, encoding="utf-8")
    proc = subprocess.run(
        [node_bin, str(harness_path), str(REPO_ROOT / "web" / "assets" / "app.js"), json.dumps(links_payload)],
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["hidden"] is False
    assert len(out["summaries"]) == 1
    assert "\u2205 absent" in out["summaries"][0]
