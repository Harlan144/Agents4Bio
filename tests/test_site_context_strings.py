"""Regression tests for first-visitor UX fixes: coding-agent wording, context summaries, and variant notes."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

import web.build as web_build  # noqa: E402


def _make_link(
    *,
    ctx: dict | None = None,
    ends: list[dict] | None = None,
    comparison: dict | None = None,
    conditions: list[dict] | None = None,
    source: str = "chemical:CHEBI:9168",
    target: str = "measured_outcome:cell growth",
    predicate_family: str = "effect_on",
) -> dict:
    ctx_obj = ctx or {"taxon": "NCBITaxon:9606"}
    end_objs = ends or [{"node": source}, {"node": target}]
    cond_list = [json.dumps(c, sort_keys=True) for c in (conditions or [])]
    comp_obj = copy.deepcopy(comparison)
    if isinstance(comp_obj, dict) and isinstance(comp_obj.get("adjusted_for"), list):
        comp_obj["adjusted_for"] = [json.dumps(x, sort_keys=True) for x in comp_obj["adjusted_for"]]
    return {
        "key": json.dumps(
            [predicate_family, [json.dumps(e, sort_keys=True) for e in end_objs], json.dumps(ctx_obj, sort_keys=True), comp_obj, cond_list],
            sort_keys=True,
        ),
        "source": source,
        "target": target,
        "directed": True,
        "predicate_family": predicate_family,
        "predicate_family_label": "has an effect on",
        "context": ctx_obj,
        "n_claims": 1,
        "n_papers": 1,
        "papers": [
            {
                "paper_id": "PMC0000001",
                "year": 2024,
                "dataset_ids": None,
                "claims": [
                    {
                        "claim_id": "PMC0000001.c01",
                        "predicate": "increases",
                        "predicate_label": "increases",
                        "direction": "increase",
                        "direction_label": "increase",
                        "significance": "significant",
                        "significance_label": "significant",
                    }
                ],
            }
        ],
        "directions": ["increase"],
        "directions_agree": True,
        "independence_rule": "different_paper_ids",
        "status": "claim",
    }


def test_format_context_summary_handles_models_taxa_unresolved_and_labels() -> None:
    ctx = {
        "anatomy": [],
        "cell_line": None,
        "cell_type": [],
        "delivery": ["in_culture", [], None, []],
        "disease": ["UNRESOLVED:tuberous sclerosis"],
        "host_taxon": None,
        "model": [["knockout", "gtr1", ""], ["knockout", "tsc1", ""]],
        "taxon": "NCBITaxon:4896",
    }
    out = web_build._format_context_summary(ctx)
    assert out == "disease: tuberous sclerosis (unresolved) · gtr1 knockout, tsc1 knockout · S. pombe"
    for bad in ("['", "']", "UNRESOLVED:", "NCBITaxon:4896"):
        assert bad not in out

    labelled = web_build._format_context_summary(
        {"model": [["knockdown", "HGNC:12363", "shRNA"]], "taxon": "NCBITaxon:9606", "host_taxon": "NCBITaxon:10090"},
        labels={"HGNC:12363": "TSC2", "NCBITaxon:9606": "Homo sapiens"},
    )
    assert labelled == "TSC2 knockdown (shRNA) · human · host: mouse"
    assert web_build._format_context_summary({}) == "context: general"


def test_link_variant_note_renders_clean_prose_for_sirolimus_context_and_conditions() -> None:
    ctx = {
        "anatomy": [],
        "cell_line": None,
        "cell_type": [],
        "delivery": ["in_culture", [], None, []],
        "disease": [],
        "host_taxon": None,
        "model": [["knockout", "gtr1", ""], ["knockout", "tsc1", ""]],
        "taxon": "NCBITaxon:4896",
    }
    ends = [
        json.dumps(
            {
                "action": "treatment",
                "dose": {"unit": "ng/ml", "value": 100},
                "entity": {},
                "node": "perturbation:treatment chemical:CHEBI:9168",
            }
        ),
        json.dumps({"node": "measured_outcome:cell growth"}),
    ]
    comparison = {"comparator": {"label": "untreated tsc1\u2206 gtr1\u2206 cells on YES medium"}, "type": "two_group"}
    conditions = [
        json.dumps(
            {
                "entity": {
                    "action": "treatment",
                    "entity": {"description": "rich yeast extract medium (YES)", "kind": "other", "label": "YES medium"},
                },
                "role": "under",
            }
        )
    ]
    lk = {
        "context": ctx,
        "key": json.dumps(["effect_on", ends, json.dumps(ctx, sort_keys=True), comparison, conditions]),
    }
    note = web_build._link_variant_note(lk)
    assert note == (
        "gtr1 knockout, tsc1 knockout · S. pombe · 100 ng/ml · "
        "vs. untreated tsc1\u2206 gtr1\u2206 cells on YES medium · under YES medium"
    )
    for raw in ("['", "']", '{"', '"}', "description", "type: two_group"):
        assert raw not in note

    # U13: nested entity wrapper {"entity": {"action": ..., "entity": {"label": "YES medium", ...}}}
    nested_entity = {
        "entity": {
            "action": "treatment",
            "entity": {"description": "rich yeast extract medium (YES)", "kind": "other", "label": "YES medium"},
        }
    }
    assert web_build._extract_entity_label(nested_entity) == "YES medium"
    assert web_build._extract_entity_label({"entity": {"entity": {"id": "HGNC:12363"}}}, labels={"HGNC:12363": "TSC2"}) == "TSC2"
    nested_lk = _make_link(
        comparison={"type": "two_group", "comparator": nested_entity},
        conditions=[{"entity": nested_entity, "role": "under"}],
    )
    nested_note = web_build._link_variant_note(nested_lk)
    assert "vs. YES medium" in nested_note
    assert "under YES medium" in nested_note


def test_link_variant_note_renders_detail_literally_without_json_parsing() -> None:
    deep_detail = "[" * 999 + "]" * 999
    deep_lk = _make_link(ends=[{"action": "treatment", "detail": deep_detail, "entity": {}, "node": "a"}, {"node": "b"}])
    deep_note = web_build._link_variant_note(deep_lk)
    assert "detail: [[[" in deep_note

    for detail in ("[1, 2]", "[]", "{}", '{"a": 1}'):
        lk = _make_link(ends=[{"action": "treatment", "detail": detail, "entity": {}, "node": "a"}, {"node": "b"}])
        note = web_build._link_variant_note(lk)
        assert f"detail: {detail}" in note


def test_link_variant_note_distinguishes_all_recorded_qualifier_fields() -> None:
    two = {"type": "two_group", "comparator": {"label": "untreated"}}

    # comparison.time
    n_24 = web_build._link_variant_note(_make_link(comparison={**two, "time": {"value": 24, "unit": "h"}}))
    n_72 = web_build._link_variant_note(_make_link(comparison={**two, "time": {"value": 72, "unit": "h"}}))
    assert "at 24 h" in n_24 and "at 72 h" in n_72 and n_24 != n_72

    # dose range on end + dose_response comparison
    r1 = web_build._link_variant_note(
        _make_link(
            ends=[{"action": "treatment", "dose": {"min": 1, "max": 10, "unit": "uM"}, "entity": {}, "node": "a"}, {"node": "b"}],
            comparison={"type": "dose_response", "dose": {"min": 1, "max": 10, "unit": "uM"}},
        )
    )
    r2 = web_build._link_variant_note(
        _make_link(
            ends=[{"action": "treatment", "dose": {"min": 50, "max": 100, "unit": "uM"}, "entity": {}, "node": "a"}, {"node": "b"}],
            comparison={"type": "dose_response", "dose": {"min": 50, "max": 100, "unit": "uM"}},
        )
    )
    assert "1-10 uM" in r1 and "dose response" in r1
    assert "50-100 uM" in r2 and "dose response" in r2
    assert r1 != r2

    # comparison.dose without end dose
    cd = web_build._link_variant_note(_make_link(comparison={"type": "dose_response", "dose": {"min": 5, "max": 25, "unit": "nM"}}))
    assert "5-25 nM" in cd

    # dose {label}
    dl_hi = web_build._link_variant_note(
        _make_link(ends=[{"action": "treatment", "dose": {"label": "high dose"}, "entity": {}, "node": "a"}, {"node": "b"}], comparison=two)
    )
    dl_lo = web_build._link_variant_note(
        _make_link(ends=[{"action": "treatment", "dose": {"label": "low dose"}, "entity": {}, "node": "a"}, {"node": "b"}], comparison=two)
    )
    assert "high dose" in dl_hi and "low dose" in dl_lo and dl_hi != dl_lo

    # condition action + dose + detail + time
    c_oe = web_build._link_variant_note(
        _make_link(
            comparison=two,
            conditions=[
                {
                    "role": "rescued_by",
                    "entity": {
                        "action": "overexpression",
                        "entity": {"kind": "gene", "label": "GENE1"},
                        "dose": {"value": 10, "unit": "nM"},
                        "detail": "plasmid A",
                    },
                }
            ],
        )
    )
    c_kd = web_build._link_variant_note(
        _make_link(
            comparison=two,
            conditions=[
                {
                    "role": "rescued_by",
                    "entity": {
                        "action": "knockdown",
                        "entity": {"kind": "gene", "label": "GENE1"},
                        "dose": {"value": 20, "unit": "nM"},
                        "detail": "shRNA B",
                    },
                }
            ],
        )
    )
    assert "rescued by overexpression of GENE1 (10 nM, plasmid A)" in c_oe
    assert "rescued by knockdown of GENE1 (20 nM, shRNA B)" in c_kd
    assert c_oe != c_kd

    # comparator action
    cmp_kd = web_build._link_variant_note(
        _make_link(comparison={"type": "two_group", "comparator": {"action": "knockdown", "entity": {"kind": "gene", "label": "GENE1"}}})
    )
    cmp_oe = web_build._link_variant_note(
        _make_link(comparison={"type": "two_group", "comparator": {"action": "overexpression", "entity": {"kind": "gene", "label": "GENE1"}}})
    )
    assert "vs. knockdown of GENE1" in cmp_kd and "vs. overexpression of GENE1" in cmp_oe and cmp_kd != cmp_oe

    # comparison type when comparator is set
    surv = web_build._link_variant_note(_make_link(comparison={"type": "survival", "comparator": {"label": "untreated"}, "time": {"value": 5, "unit": "d"}}))
    twog = web_build._link_variant_note(_make_link(comparison={"type": "two_group", "comparator": {"label": "untreated"}, "time": {"value": 5, "unit": "d"}}))
    assert "survival" in surv and "two group" not in twog and surv != twog

    # entity.form (isoform & modifications + relative_to_total), entity.taxon, entity.description
    f2 = web_build._link_variant_note(
        _make_link(ends=[{"action": "overexpression", "entity": {"form": {"isoform": "isoform 2"}}, "node": "a"}, {"node": "b"}], comparison=two)
    )
    f3 = web_build._link_variant_note(
        _make_link(ends=[{"action": "overexpression", "entity": {"form": {"isoform": "isoform 3"}}, "node": "a"}, {"node": "b"}], comparison=two)
    )
    assert "isoform 2" in f2 and "isoform 3" in f3 and f2 != f3

    pmod = web_build._link_variant_note(
        _make_link(
            ends=[
                {"node": "a"},
                {
                    "form": {
                        "modifications": [{"type": "phosphorylation", "residue": "S", "position": 421}],
                        "relative_to_total": True,
                    },
                    "taxon": "NCBITaxon:10090",
                    "description": "custom assay construct",
                    "node": "b",
                },
            ],
            comparison=two,
        )
    )
    assert "phosphorylation S421, relative to total" in pmod
    assert "mouse" in pmod
    assert "custom assay construct" in pmod

    # adjusted_for covariates (JSON-encoded in key) with label lookup
    adj = web_build._link_variant_note(
        _make_link(
            comparison={
                "type": "two_group",
                "comparator": {"label": "untreated"},
                "adjusted_for": [{"label": "age"}, {"kind": "gene", "id": "HGNC:12363"}],
            }
        ),
        labels={"HGNC:12363": "TSC2"},
    )
    assert "adjusted for age, TSC2" in adj


def test_render_claims_map_body_uses_only_registry_node_labels_and_escapes_html() -> None:
    xss = '"><img src=x onerror=alert(1)>'
    nodes = [
        {
            "id": "gene_set:NCBITaxon:9606",
            "kind": "gene_set",
            "kind_label": "gene set",
            "key": "NCBITaxon:9606",
            "label": "SPOOFED_ZEBRAFISH",
            "has_registry_id": False,
            "n_claims": 1,
            "n_papers": 1,
        },
        {
            "id": "gene:HGNC:12363",
            "kind": "gene",
            "kind_label": "gene",
            "key": "HGNC:12363",
            "label": "TSC2",
            "has_registry_id": True,
            "n_claims": 2,
            "n_papers": 1,
        },
        {
            "id": "measured_outcome:cell growth",
            "kind": "measured_outcome",
            "kind_label": "measured outcome",
            "key": "cell growth",
            "label": "cell growth",
            "has_registry_id": False,
            "n_claims": 2,
            "n_papers": 1,
        },
    ]
    lk1 = _make_link(
        ctx={"taxon": "NCBITaxon:9606", "model": [["knockdown", "HGNC:12363", ""]]},
        ends=[{"node": "gene:HGNC:12363"}, {"node": "measured_outcome:cell growth"}],
        comparison={"type": "two_group", "comparator": {"label": "ctrl" + xss}},
        source="gene:HGNC:12363",
        target="measured_outcome:cell growth",
    )
    lk2 = _make_link(
        ctx={"taxon": "NCBITaxon:9606", "anatomy": ["tissue" + xss]},
        ends=[{"node": "gene:HGNC:12363"}, {"node": "measured_outcome:cell growth"}],
        comparison={"type": "two_group", "comparator": {"label": "vehicle"}},
        source="gene:HGNC:12363",
        target="measured_outcome:cell growth",
    )
    cm = {
        "schema_version": "0.1",
        "independence_rules": {"different_paper_ids": "two claims of different papers"},
        "authors": "No author list recorded.",
        "counts": {
            "claims": 2,
            "nodes": len(nodes),
            "links": 2,
            "edge": 0,
            "claim": 2,
            "links_by_independence_rule": {"different_paper_ids": 2},
            "left_out": 0,
        },
        "nodes": nodes,
        "links": [lk1, lk2],
        "left_out": [],
    }
    export = {
        "claims_map": cm,
        "observed_disease_edges": [],
        "excluded_entries": [],
        "counts": {
            "diseases_exported": 0,
            "papers_in_export": 1,
            "claims_on_exported_pages": 0,
            "claims_in_exported_papers": 2,
            "associated_genes_open_core": 0,
            "associated_genes_with_claims": 0,
            "claims_map_links": 2,
            "claims_map_edges": 0,
            "contributors_with_points": 0,
            "total_points": 0,
            "excluded_entries": 0,
            "legacy_entries_excluded": 0,
        },
    }
    body = web_build._render_claims_map_body(export)
    assert "SPOOFED_ZEBRAFISH" not in body
    assert "TSC2 knockdown · human" in body
    assert "<img src=x onerror" not in body
    assert "&lt;img src=x onerror=alert(1)&gt;" in body


def test_coding_agent_copy_drops_chatgpt_and_states_setup_requirements() -> None:
    join_box = web_build._render_join_box("https://agents4bio.com", setup_href="join/index.html#agent-setup")
    expected = (
        "Paste into a coding agent (Claude Code, Codex, Cursor, Antigravity) "
        "to add 1 paper, a batch, or set up a recurring run."
    )
    assert expected in join_box
    assert "&mdash;" not in join_box
    assert "\u2014" not in join_box
    assert "One-time setup (WSL2 on Windows)" not in join_box
    assert "ChatGPT" not in join_box
    assert "~5 min" not in join_box

    join_body = web_build._render_join_body("https://agents4bio.com", join_md="# Join\n\nBody.\n")
    assert "an AI coding tool running on your computer (such as Claude Code, Codex, Cursor, or Antigravity)" in join_body
    assert "You do not need to write code yourself:" in join_body
    assert "WSL2" in join_body
    assert "a4b fetch-registry-index" in join_body
    assert "ChatGPT" not in join_body
    assert "~5 min" not in join_body
    assert "terminal tool" not in join_body

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "Paste one prompt into a coding agent (Claude Code, Codex, Cursor, Antigravity). One-time setup (WSL2 on Windows):" in readme
    assert "ChatGPT" not in readme
    assert "~5 min" not in readme
    assert "\u2014" not in readme
