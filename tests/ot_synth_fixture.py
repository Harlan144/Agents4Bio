"""Test-only helpers for the 100% synthetic KAN-171 Open Targets fixture (MONDO:9999001)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from a4b.registry import Registry

REPO_ROOT = Path(__file__).resolve().parents[1]
PID = "PMC9900129"

SYNTH_DISEASE = "MONDO:9999001"
SYNTH_DISEASE_RAW = "MONDO_9999001"
SYNTH_DISEASE_ALT = "MONDO:9999002"
SYNTH_DISEASE_NAME = "synthetic fixture condition A"

SYNTH_GENE_A = "ENSG99900000001"
SYNTH_GENE_B = "ENSG99900000002"
SYNTH_GENE_C = "ENSG99900000003"
SYNTH_GENE_D = "ENSG99900000004"
SYNTH_GENE_E = "ENSG99900000005"
SYNTH_GENE_J = "ENSG99900000010"
SYNTH_GENE_Q = "ENSG99900000017"
SYNTH_GENE_R = "ENSG99900000018"
SYNTH_GENE_T = "ENSG99900000020"

SYNTH_MOUSE_B = "ENSMUSG99900000002"
SYNTH_MOUSE_C = "ENSMUSG99900000003"
SYNTH_MOUSE_J = "ENSMUSG99900000010"
SYNTH_MOUSE_R = "ENSMUSG99900000018"
SYNTH_MOUSE_T = "ENSMUSG99900000020"
SYNTH_MOUSE_OBJ = "ENSMUSG99900000901"

SYNTH_DRUG_GAMMA = "CHEMBL9990003"
SYNTH_DRUG_LAMBDA = "CHEMBL9990011"
SYNTH_DRUG_MU = "CHEMBL9990012"

HUMAN = "NCBITaxon:9606"
MOUSE = "NCBITaxon:10090"

_HUMAN_SYMBOLS = {
    SYNTH_GENE_A: "SYNTH_GENE_A",
    SYNTH_GENE_B: "SYNTH_GENE_B",
    SYNTH_GENE_C: "SYNTH_GENE_C",
    SYNTH_GENE_D: "SYNTH_GENE_D",
    SYNTH_GENE_E: "SYNTH_GENE_E",
    SYNTH_GENE_J: "SYNTH_GENE_J",
    SYNTH_GENE_Q: "SYNTH_GENE_Q",
    SYNTH_GENE_R: "SYNTH_GENE_R",
    SYNTH_GENE_T: "SYNTH_GENE_T",
}

_MOUSE_ORTHOLOGS = [
    (SYNTH_MOUSE_B, "Synth_b", SYNTH_GENE_B, "one2one", "1:1", True),
    (SYNTH_MOUSE_C, "Synth_c", SYNTH_GENE_C, "one2many", "1:n", True),
    (SYNTH_MOUSE_J, "Synth_j", SYNTH_GENE_J, "one2one", "1:1", True),
    (SYNTH_MOUSE_R, "Synth_r", SYNTH_GENE_R, "one2one", "1:1", True),
    (SYNTH_MOUSE_T, "Synth_t", SYNTH_GENE_T, "one2one", "1:1", False),
]


def with_synth_ot_registry(reg: Registry) -> Registry:
    """Register synthetic MONDO:9999001 and ENSG999* / ENSMUSG999* terms in memory on reg."""
    terms: list[dict[str, Any]] = [
        {"id": SYNTH_DISEASE, "type": "disease", "name": SYNTH_DISEASE_NAME, "synonyms": []},
        {"id": SYNTH_DISEASE_ALT, "type": "disease", "name": "synthetic fixture condition B", "synonyms": []},
        {"id": SYNTH_MOUSE_OBJ, "type": "gene", "taxon": MOUSE, "name": "Synth_obj", "synonyms": []},
    ]
    for gid, sym in _HUMAN_SYMBOLS.items():
        terms.append({"id": gid, "type": "gene", "taxon": HUMAN, "name": sym, "synonyms": []})
    for mid, mname, _, _, _, _ in _MOUSE_ORTHOLOGS:
        terms.append({"id": mid, "type": "gene", "taxon": MOUSE, "name": mname, "synonyms": []})

    for term in terms:
        reg._seed[term["id"]] = term
        reg._get_cache.pop(term["id"], None)

    existing = {(r.get("subject"), r.get("object"), r.get("predicate")) for r in reg.relations}
    for mid, _, hid, rel_type, card, hc in _MOUSE_ORTHOLOGS:
        key = (mid, hid, "ortholog_of")
        if key not in existing:
            reg.relations.append({
                "subject": mid,
                "predicate": "ortholog_of",
                "object": hid,
                "relation_type": rel_type,
                "cardinality": card,
                "is_high_confidence": hc,
                "goc_score": 100.0,
                "source": "Synthetic Test",
                "release": "test",
            })
            existing.add(key)
    return reg


def patch_registry_load(monkeypatch: Any) -> None:
    """Wrap Registry.load and schema_v02._default_registry so CLI callers see synthetic OT terms."""
    from a4b import schema_v02

    orig_load = Registry.load.__func__

    def _patched(cls: type[Registry], *args: Any, **kwargs: Any) -> Registry:
        return with_synth_ot_registry(orig_load(cls, *args, **kwargs))

    monkeypatch.setattr(Registry, "load", classmethod(_patched))
    monkeypatch.setattr(schema_v02, "_default_registry", lambda repo_root: Registry.load(Path(repo_root)))


def stage_synth_kan129_papers(
    root: Path,
    *,
    licence: str | None = None,
    claims: list[dict[str, Any]] | None = None,
    context: dict[str, Any] | None = None,
    subdir: str = "papers",
) -> Path:
    """Write a synthetic format 0.4 PMC9900129 entry to root/<subdir>/PMC9900129 for MONDO:9999001 and synthetic mouse genes."""
    papers_root = root / subdir if subdir else root
    dest = papers_root / PID
    dest.mkdir(parents=True, exist_ok=True)

    paper_doc = {
        "schema_version": "0.4",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "paper_id": PID,
        "kind": "research",
        "pmid": None,
        "pmcid": PID,
        "doi": None,
        "title": "Synthetic test entry: renal epithelial Tsc1 loss in mice",
        "year": 2026,
        "journal": "Synthetic fixture, not a real paper",
        "access_status": "open_access_reuse" if licence is not None else "closed_access",
        "license": licence,
        "retracted": False,
        "provenance": {"contributor": "test_fixture", "agent": "a4b", "model": "hand-written"},
    }
    (dest / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")

    ctx: dict[str, Any] = {
        "context_id": "ctx_kidney_tsc1_ko",
        "taxon": MOUSE,
        "strain_or_population": "C57BL/6J",
        "anatomy": [{"kind": "anatomy", "id": "UBERON:0002113", "label": "kidney"}],
        "cell_type": [{"kind": "cell_type", "id": "CL:0002306", "label": "epithelial cell of proximal tubule"}],
        "model_id": "m_tsc1_ko",
        "model_system": "animal_in_vivo",
        "sex": "mixed",
        "age_or_stage": "12 weeks",
        "disease_state": {"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME},
    }
    if context is not None:
        for k, v in context.items():
            if k == "disease_state" and isinstance(v, str) and v != "healthy":
                ctx[k] = {"kind": "disease", "id": v, "label": v}
            elif k == "anatomy" and isinstance(v, str):
                if v == "":
                    ctx[k] = []
                elif v.startswith("UNRESOLVED:"):
                    ctx[k] = [{"kind": "anatomy", "label": v.removeprefix("UNRESOLVED:")}]
                else:
                    ctx[k] = [{"kind": "anatomy", "id": v, "label": v}]
            elif k == "cell_type" and (v is None or isinstance(v, str)):
                if v is None:
                    ctx[k] = []
                elif v.startswith("UNRESOLVED:"):
                    ctx[k] = [{"kind": "cell_type", "label": v.removeprefix("UNRESOLVED:")}]
                else:
                    ctx[k] = [{"kind": "cell_type", "id": v, "label": v}]
            else:
                ctx[k] = v

    exp_taxon = ctx["taxon"]
    if exp_taxon == MOUSE:
        model_perts = [{"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_MOUSE_B, "label": "Synth_b"}}]
        model_delivery: dict[str, Any] = {"mode": "conditional", "driver": {"label": "renal tubule Cre driver"}}
        exp_var: dict[str, Any] = {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_MOUSE_B, "label": "Synth_b"}}
    else:
        model_perts = []
        model_delivery = {"mode": "not_stated"}
        exp_var = {"action": "knockout", "entity": {"kind": "gene", "label": "target"}, "delivery": {"mode": "not_stated"}}

    exp_doc = {
        "schema_version": "0.4",
        "paper_id": PID,
        "models": [
            {
                "model_id": "m_tsc1_ko",
                "taxon": exp_taxon,
                "perturbations": model_perts,
                "delivery": model_delivery,
                "models_disease": [],
            }
        ],
        "contexts": [ctx],
        "experiments": [
            {
                "experiment_id": f"{PID}.e01",
                "locator": "Figure 2A-D",
                "assay": "OBI:0000854",
                "design": "controlled_laboratory_experiment",
                "context_id": "ctx_kidney_tsc1_ko",
                "variable": exp_var,
                "reported_n": 12,
                "reported_unit": "animal",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }
        ],
    }
    (dest / "experiments.yaml").write_text(yaml.safe_dump(exp_doc, sort_keys=False), encoding="utf-8")

    default_claims = [
        {
            "claim_id": f"{PID}.c01",
            "subject": {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_MOUSE_B, "label": "Synth_b"}},
            "predicate": "increases",
            "object": {"kind": "gene", "id": SYNTH_MOUSE_OBJ, "label": "Synth_obj"},
            "direction": "increase",
            "magnitude": None,
            "context_id": "ctx_kidney_tsc1_ko",
            "comparison": {"type": "two_group", "comparator": {"label": "wild-type control"}},
            "significance": "significant",
            "claim_type": "quantitative_result",
            "asserted_strength": "causal",
            "author_certainty": "demonstrated",
            "backed_by": [f"{PID}.e01"],
            "reported_stats": {"p_value": 0.002, "n_per_group": 6},
            "rests_on": "text",
            "locator": {
                "section": "Results",
                "figure_or_table": "Figure 2B",
                "quote": "Loss of Tsc1 in proximal tubule cells increased Rps6 protein in the kidney (p = 0.002; Figure 2B).",
            },
        },
        {
            "claim_id": f"{PID}.c02",
            "subject": {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_MOUSE_B, "label": "Synth_b"}},
            "predicate": "increases",
            "object": {"kind": "gene", "id": SYNTH_MOUSE_J, "label": "Synth_j"},
            "direction": "increase",
            "magnitude": None,
            "context_id": "ctx_kidney_tsc1_ko",
            "comparison": {"type": "two_group", "comparator": {"label": "wild-type control"}},
            "significance": "significant",
            "claim_type": "quantitative_result",
            "asserted_strength": "causal",
            "author_certainty": "demonstrated",
            "backed_by": [f"{PID}.e01"],
            "reported_stats": {"p_value": 0.01, "n_per_group": 6},
            "rests_on": "text",
            "locator": {
                "section": "Results",
                "figure_or_table": "Figure 2D",
                "quote": "Pkd1 protein was also higher in Tsc1-deficient proximal tubule cells (p = 0.01; Figure 2D).",
            },
        },
    ]
    claims_doc = {
        "schema_version": "0.4",
        "paper_id": PID,
        "claims": default_claims if claims is None else claims,
        "citations": [],
    }
    (dest / "claims.yaml").write_text(yaml.safe_dump(claims_doc, sort_keys=False), encoding="utf-8")
    return papers_root
