"""KAN-136: weaker, graded gene-only links for perturbations of curated disease genes with no disease on record."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import socket
import sys
from typing import Any

import jsonschema
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.compiler import compile_edge_views
from a4b.disease_view import (
    CURATED_GENETIC_SOURCES,
    DISEASE_MATCH,
    DISEASE_MATCH_ALIAS,
    GENE_ONLY_GRADE,
    disease_view,
    render_disease_view,
)
from a4b.imports import LAYERS, SCHEMAS, build_open_targets_tables
from a4b.registry import Registry
from a4b.site import SCHEMA_FILE, disease_data, export_site_data, render_disease_page
import web.build as web_build
from ot_synth_fixture import (
    SYNTH_DISEASE,
    SYNTH_DISEASE_ALT,
    SYNTH_DISEASE_NAME,
    SYNTH_DISEASE_RAW,
    SYNTH_GENE_A,
    SYNTH_GENE_B,
    SYNTH_GENE_E,
    SYNTH_GENE_R,
    SYNTH_MOUSE_B,
    SYNTH_MOUSE_R,
    patch_registry_load,
    with_synth_ot_registry,
)

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
TSC_PAPER_DIR = REPO_ROOT / "papers" / "PMC1072" / "PMC10724693"
TSC_DISEASE = "MONDO:0001734"
TSC2_HUMAN = "ENSG00000103197"
TSC2_MOUSE = "ENSMUSG00000002496"
HUMAN = "NCBITaxon:9606"
MOUSE = "NCBITaxon:10090"
KIDNEY = "UBERON:0002113"
RNA_SEQ = "OBI:0001271"
XIST_MOUSE = "ENSMUSG00000086503"
SUBTYPE_DISEASE = "MONDO:0008612"
SYNTH_ALIAS = "SYNTH_COND_A"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    patch_registry_load(monkeypatch)


@pytest.fixture(scope="module")
def reg() -> Registry:
    r = with_synth_ot_registry(Registry.load(REPO_ROOT))
    r._seed[SYNTH_DISEASE] = {
        "id": SYNTH_DISEASE,
        "type": "disease",
        "name": SYNTH_DISEASE_NAME,
        "synonyms": [SYNTH_ALIAS],
    }
    r._get_cache.pop(SYNTH_DISEASE, None)
    return r


@pytest.fixture(scope="module")
def views(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("kan136_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=list(LAYERS))
    return out / "views"


def _write_v04_entry(
    root: Path,
    paper_id: str,
    *,
    contexts: list[dict[str, Any]],
    claims: list[dict[str, Any]],
    models: list[dict[str, Any]] | None = None,
    experiments: list[dict[str, Any]] | None = None,
    license_str: str = "CC-BY-4.0",
    retracted: bool = False,
    title: str | None = None,
) -> Path:
    pdir = root / paper_id
    pdir.mkdir(parents=True, exist_ok=True)
    paper = {
        "schema_version": "0.4",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "paper_id": paper_id,
        "pmcid": paper_id,
        "title": title or f"Synthetic KAN-136 paper {paper_id}",
        "year": 2026,
        "journal": "Synthetic Biology Journal",
        "kind": "research",
        "access_status": "open_access_reuse",
        "license": license_str,
        "retracted": retracted,
        "provenance": {"contributor": "kan136-test", "agent": "a4b", "model": "none"},
    }
    exps = experiments if experiments is not None else [
        {
            "experiment_id": f"e_{ctx['context_id']}",
            "locator": "Results",
            "assay": RNA_SEQ,
            "design": "controlled_laboratory_experiment",
            "context_id": ctx["context_id"],
            "variable": {
                "action": "knockout",
                "entity": (
                    {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"}
                    if ctx["taxon"] == HUMAN
                    else {"kind": "gene", "id": SYNTH_MOUSE_B, "label": "Synth_b"}
                ),
                "delivery": {"mode": "in_culture"},
            },
            "reported_n": 6,
            "reported_unit": "animal",
            "data_availability": {"kind": "not_deposited"},
        }
        for ctx in contexts
    ]
    exp_doc = {
        "schema_version": "0.4",
        "paper_id": paper_id,
        "models": models or [],
        "contexts": contexts,
        "experiments": exps,
    }
    claims_doc = {
        "schema_version": "0.4",
        "paper_id": paper_id,
        "claims": claims,
        "citations": [],
    }
    for name, doc in (("paper.yaml", paper), ("experiments.yaml", exp_doc), ("claims.yaml", claims_doc)):
        (pdir / name).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return pdir


def _ctx(
    cid: str,
    disease_state: Any = None,
    *,
    taxon: str = MOUSE,
    model_id: str | None = None,
    anatomy: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "context_id": cid,
        "taxon": taxon,
        "anatomy": anatomy if anatomy is not None else [],
        "cell_type": [],
        "model_system": "animal_in_vivo" if taxon == MOUSE else "human_in_vivo",
        "sex": "mixed",
        "age_or_stage": "adult",
        "disease_state": disease_state,
    }
    if model_id is not None:
        out["model_id"] = model_id
    return out


def _bio_claim(
    claim_id: str,
    subject: dict[str, Any],
    predicate: str,
    obj: dict[str, Any],
    direction: str,
    context_id: str,
    *,
    claim_type: str = "qualitative_result",
    asserted_strength: str = "causal",
    comparison: dict[str, Any] | None = None,
    quote: str = "Synthetic sentence verifying the finding in the manuscript text.",
) -> dict[str, Any]:
    c: dict[str, Any] = {
        "claim_id": claim_id,
        "claim_kind": "biological",
        "subject": subject,
        "predicate": predicate,
        "object": obj,
        "direction": direction,
        "context_id": context_id,
        "backed_by": [f"e_{context_id}"],
        "claim_type": claim_type,
        "asserted_strength": asserted_strength,
        "author_certainty": "demonstrated",
        **({"significance": "significant"} if claim_type != "open_question" else {}),
        "rests_on": "text",
        "locator": {"section": "Results", "quote": quote},
    }
    if comparison is not None:
        c["comparison"] = comparison
    return c


def _compile_tsc_views(tmp_path: Path) -> Path:
    build_open_targets_tables(OT_FIXTURE, tmp_path / "tables")
    rows = []
    for i, (src, score) in enumerate((("uniprot_variants", 0.990), ("orphanet", 0.608), ("uniprot_literature", 0.608))):
        row = {name: None for name in SCHEMAS["assertions"].names}
        row.update(
            assertion_id=f"tsc2-{i}",
            subject_id=TSC2_HUMAN,
            subject_type="gene",
            subject_name="TSC2",
            object_id=TSC_DISEASE,
            object_type="disease",
            object_name="tuberous sclerosis complex",
            relationship_source=src,
            original_source=src,
            aggregator="open_targets",
            release="26.09",
            score=score,
            publication_ids=[],
            source_tier="T0",
            licence="CC-BY 4.0",
            licence_layer="open_core",
        )
        rows.append(row)
    pq.write_table(pa.Table.from_pylist(rows, schema=SCHEMAS["assertions"]), tmp_path / "tsc2_contrib.parquet")
    compile_edge_views(
        tmp_path / "tables",
        tmp_path / "views",
        combine=["open_core"],
        contributed=[tmp_path / "tsc2_contrib.parquet"],
    )
    return tmp_path / "views"


def test_tsc_trial_entry_keeps_six_disease_claims_and_links_eight_gene_only_claims(
    reg: Registry, tmp_path: Path
) -> None:
    tsc_views = _compile_tsc_views(tmp_path / "ot")
    papers_root = tmp_path / "papers"
    shutil.copytree(TSC_PAPER_DIR, papers_root / "PMC10724693")

    v = disease_view(TSC_DISEASE, papers_root, tsc_views, layer="open_core", reg=reg)

    # 6 claims record TSC (c01..c04, c14 link as subject_perturbation; c13 is non-perturbation in claims_not_linked)
    assert v["n_claims"] == 14
    assert v["n_claims_recording_disease"] == 6
    assert v["n_claims_linked"] == 5
    assert v["n_claims_linked_exact"] == 5
    assert v["n_claims_linked_resolved_label"] == 0
    assert {lk["claim_id"] for lk in v["links"]} == {f"PMC10724693.c0{i}" for i in (1, 2, 3, 4)} | {"PMC10724693.c14"}
    assert all(lk["disease_match"] == DISEASE_MATCH for lk in v["links"])
    assert [nl["claim_id"] for nl in v["claims_not_linked"]] == ["PMC10724693.c13"]

    # The 8 claims with no disease on record (c05..c12) appear at the weaker grade under TSC2 without vectors_dir
    expected_gene_only = {f"PMC10724693.c{i:02d}" for i in range(5, 13)}
    assert v["n_gene_only_claims"] == 8
    assert {lk["claim_id"] for lk in v["gene_only_links"]} == expected_gene_only
    assert all(lk["disease_link"] == GENE_ONLY_GRADE for lk in v["gene_only_links"])
    assert all(lk["disease_match"] == GENE_ONLY_GRADE for lk in v["gene_only_links"])
    assert all(lk["grade"] == "ortholog_one2one" for lk in v["gene_only_links"])
    assert v["claims_without_disease"] == []

    tsc2 = next(g for g in v["parts"]["genes_associated"]["rows"] if g["gene_id"] == TSC2_HUMAN)
    assert {c["claim_id"] for c in tsc2["linked_claims"]} == {f"PMC10724693.c0{i}" for i in (1, 2, 3, 4)} | {"PMC10724693.c14"}
    assert {c["claim_id"] for c in tsc2["gene_only_linked_claims"]} == expected_gene_only

    # Gene-only claims never yield tissue/cell-type/regulation rows (only the 5 direct claims do, and none of c05..c12)
    for key in ("tissues_affected", "cell_types_affected", "genes_regulating"):
        row_cids = {cid for r in v["parts"][key]["rows"] for cid in r["claim_ids"]}
        assert row_cids.isdisjoint(expected_gene_only)
    # Note: ctx_mouse_vsvz_electroporated is site_delivered, so its 5 direct claims are in unresolved
    for kind in ("tissue", "cell_type"):
        unres_cids = {u["claim_id"] for u in v["unresolved"][kind]}
        assert unres_cids.isdisjoint(expected_gene_only)

    rendered = render_disease_view(v)
    assert f"Gene-only weaker-grade claims ({GENE_ONLY_GRADE}) attached under curated-genetic disease genes: 8 (no disease recorded on context)." in rendered
    assert f"[claims: 5 exact, 8 {GENE_ONLY_GRADE}]" in rendered

    # Export to site JSON, validate schema, render HTML + web/build.py
    export_dir = tmp_path / "export"
    export_site_data([TSC_DISEASE], papers_root, tsc_views, export_dir, include_share_alike=False, reg=reg)
    d_doc = json.loads((export_dir / "MONDO_0001734.json").read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    assert list(jsonschema.Draft202012Validator(schema).iter_errors(d_doc)) == []

    assert d_doc["stats"]["claims_from_papers"] == 5
    assert d_doc["stats"]["gene_only_claims"] == 8
    assert {c["claim_id"] for c in d_doc["gene_only_claims"]} == expected_gene_only
    tsc2_exp = next(g for g in d_doc["genes"] if g["gene_id"] == TSC2_HUMAN)
    assert {c["claim_id"] for c in tsc2_exp["gene_only_linked_claims"]} == expected_gene_only

    page_html = render_disease_page(d_doc)
    assert 'id="gene-only"' in page_html
    assert "gene-only link (no disease on record; curated genetic source)" in page_html

    site_out = tmp_path / "site_out"
    web_build.build_first_slice(export_dir, site_out, repo_root=REPO_ROOT)
    checked = web_build.load_checked_export(export_dir, REPO_ROOT)
    assert checked["counts"]["claims_on_exported_pages"] == 5
    assert len(checked["gene_only_claims"]) == 8
    assert "5 claims linked &middot; 8 gene-only claims" in (site_out / "desk" / "index.html").read_text(encoding="utf-8")
    map_html = (site_out / "map" / "index.html").read_text(encoding="utf-8")
    assert 'id="gene-only-claims"' in map_html


def test_gene_only_yields_no_tissue_or_coverage_inflation_and_separates_from_resolved_label(
    reg: Registry, views: Path, tmp_path: Path
) -> None:
    papers_root = tmp_path / "papers"
    ko_b = {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_MOUSE_B, "label": "Synth_b"}}
    contexts = [
        _ctx("no_disease", None, taxon=MOUSE, anatomy=[{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}]),
        _ctx("alias_disease", {"kind": "disease", "label": SYNTH_ALIAS}, taxon=HUMAN),
        _ctx("exact_disease", {"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME}, taxon=HUMAN),
    ]
    claims = [
        _bio_claim(
            "c01",
            ko_b,
            "increases",
            {"kind": "measured_outcome", "label": "pathway readout A"},
            "increase",
            "no_disease",
            comparison={"type": "two_group", "comparator": {"label": "wild-type"}},
        ),
        _bio_claim(
            "c02",
            {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_GENE_E, "label": "SYNTH_GENE_E"}},
            "increases",
            {"kind": "measured_outcome", "label": "pathway readout B"},
            "increase",
            "alias_disease",
            comparison={"type": "two_group", "comparator": {"label": "wild-type"}},
        ),
        _bio_claim(
            "c03",
            {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"}},
            "increases",
            {"kind": "measured_outcome", "label": "pathway readout C"},
            "increase",
            "exact_disease",
            comparison={"type": "two_group", "comparator": {"label": "wild-type"}},
        ),
    ]
    _write_v04_entry(papers_root, "PMC9913601", contexts=contexts, claims=claims)

    v = disease_view(SYNTH_DISEASE, papers_root, views, layer="open_core", reg=reg)
    # Direct links: c02 (resolved_label) + c03 (exact_id); never c01 (gene_only_weaker)
    assert v["n_claims_linked"] == 2
    assert v["n_claims_linked_exact"] == 1
    assert v["n_claims_linked_resolved_label"] == 1
    assert v["n_gene_only_claims"] == 1
    assert {lk["claim_id"] for lk in v["links"]} == {"PMC9913601.c02", "PMC9913601.c03"}
    assert [lk["claim_id"] for lk in v["gene_only_links"]] == ["PMC9913601.c01"]
    assert v["parts"]["tissues_affected"]["rows"] == []
    assert v["parts"]["cell_types_affected"]["rows"] == []
    assert {cid for r in v["parts"]["genes_regulating"]["rows"] for cid in r["claim_ids"]} == {
        "PMC9913601.c02",
        "PMC9913601.c03",
    }

    export_dir = tmp_path / "export"
    export_site_data([SYNTH_DISEASE], papers_root, views, export_dir, include_share_alike=False, reg=reg)
    d_doc = json.loads((export_dir / f"{SYNTH_DISEASE_RAW}.json").read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    assert list(jsonschema.Draft202012Validator(schema).iter_errors(d_doc)) == []
    assert d_doc["stats"]["claims_from_papers"] == 1
    assert d_doc["stats"]["gene_only_claims"] == 1
    # coverage.genes_with_claims counts exact_id direct links only (c03 on SYNTH_GENE_A),
    # never resolved_label (c02 on SYNTH_GENE_E) or gene_only_weaker (c01 on SYNTH_GENE_B)
    assert d_doc["coverage"]["genes_with_claims"] == 1


def test_gene_only_strict_negative_controls(reg: Registry, views: Path, tmp_path: Path) -> None:
    papers_root = tmp_path / "papers"
    ko_b = {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_MOUSE_B, "label": "Synth_b"}}
    ko_xist = {"action": "knockout", "entity": {"kind": "gene", "id": XIST_MOUSE, "label": "Xist"}}
    ko_mtor = {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_MOUSE_R, "label": "Synth_r"}}

    contexts = [
        _ctx("c_other_dis", {"kind": "disease", "id": SYNTH_DISEASE_ALT, "label": "synthetic fixture condition B"}),
        _ctx("c_subtype", {"kind": "disease", "id": SUBTYPE_DISEASE, "label": "tuberous sclerosis 1"}),
        _ctx("c_unresolved_dis", {"kind": "disease", "label": "unresolvable syndrome xyz"}),
        _ctx("c_none", None, anatomy=[{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}]),
        _ctx("c_healthy", "healthy", anatomy=[{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}]),
    ]
    claims = [
        # 1. Perturbs curated disease gene, but records a DIFFERENT disease -> NO link
        _bio_claim(
            "c01",
            ko_b,
            "increases",
            {"kind": "measured_outcome", "label": "out 1"},
            "increase",
            "c_other_dis",
            comparison={"type": "two_group", "comparator": {"label": "WT"}},
        ),
        # 2. Perturbs curated disease gene, but records a subtype disease -> NO link
        _bio_claim(
            "c02",
            ko_b,
            "increases",
            {"kind": "measured_outcome", "label": "out 2"},
            "increase",
            "c_subtype",
            comparison={"type": "two_group", "comparator": {"label": "WT"}},
        ),
        # 3. Unresolved disease label on context -> NO link (blocks gene-only too)
        _bio_claim(
            "c03",
            ko_b,
            "increases",
            {"kind": "measured_outcome", "label": "out 3"},
            "increase",
            "c_unresolved_dis",
            comparison={"type": "two_group", "comparator": {"label": "WT"}},
        ),
        # 4. Subject is NOT a perturbation (RNA observation) with no disease -> NO gene-only link
        _bio_claim(
            "c04",
            {"kind": "rna", "id": SYNTH_MOUSE_B, "label": "Synth_b"},
            "differs_between",
            {"kind": "measured_outcome", "label": "out 4"},
            "increase",
            "c_none",
            asserted_strength="associational",
            comparison={"type": "two_group", "comparator": {"label": "baseline"}},
        ),
        # 5. Gene with NO human ortholog -> NO gene-only link
        _bio_claim(
            "c05",
            ko_xist,
            "increases",
            {"kind": "measured_outcome", "label": "out 5"},
            "increase",
            "c_none",
            comparison={"type": "two_group", "comparator": {"label": "WT"}},
        ),
        # 6. Gene associated ONLY via non-curated sources (MTOR = europepmc/open_targets in combined) -> NO gene-only link
        _bio_claim(
            "c06",
            ko_mtor,
            "increases",
            {"kind": "measured_outcome", "label": "out 6"},
            "increase",
            "c_healthy",
            comparison={"type": "two_group", "comparator": {"label": "WT"}},
        ),
        # 7. Open question perturbing curated disease gene with no disease -> NO gene-only link
        _bio_claim(
            "c07",
            ko_b,
            "increases",
            {"kind": "anatomy", "id": KIDNEY, "label": "kidney"},
            "not_stated",
            "c_none",
            claim_type="open_question",
            asserted_strength="associational",
        ),
        # 8. Context has no disease, but object names ANOTHER disease by ID -> NO gene-only link
        _bio_claim(
            "c08",
            ko_b,
            "increases",
            {"kind": "disease", "id": SYNTH_DISEASE_ALT, "label": "synthetic fixture condition B"},
            "increase",
            "c_none",
            comparison={"type": "two_group", "comparator": {"label": "WT"}},
        ),
        # 9. Context has no disease, but object names ANOTHER unresolved disease -> NO gene-only link
        _bio_claim(
            "c09",
            ko_b,
            "increases",
            {"kind": "disease", "label": "unrelated syndrome abc"},
            "increase",
            "c_none",
            comparison={"type": "two_group", "comparator": {"label": "WT"}},
        ),
    ]
    _write_v04_entry(papers_root, "PMC9913602", contexts=contexts, claims=claims)

    for layer in ("open_core", "combined"):
        v = disease_view(SYNTH_DISEASE, papers_root, views, layer=layer, reg=reg)
        assert v["links"] == []
        assert v["gene_only_links"] == []
        assert v["n_claims_linked"] == 0
        assert v["n_gene_only_claims"] == 0
        assert v["parts"]["tissues_affected"]["rows"] == []
        assert v["parts"]["cell_types_affected"]["rows"] == []
        assert v["parts"]["genes_regulating"]["rows"] == []
        if layer == "combined":
            assert v["n_excluded_gene_only_claims"] == 1
            assert v["excluded_gene_only_claims"][0]["claim_id"] == "PMC9913602.c06"
            assert v["excluded_gene_only_claims"][0]["gene_id"] == SYNTH_GENE_R
            assert set(v["excluded_gene_only_claims"][0]["sources"]).isdisjoint(CURATED_GENETIC_SOURCES)

    # Positive twin for object-disease check: object naming D itself with no context disease still gets gene_only_weaker
    papers_obj_d = tmp_path / "obj_d"
    _write_v04_entry(
        papers_obj_d,
        "PMC9913604",
        contexts=[_ctx("c_none", None)],
        claims=[
            _bio_claim(
                "c01",
                ko_b,
                "increases",
                {"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME},
                "increase",
                "c_none",
                comparison={"type": "two_group", "comparator": {"label": "WT"}},
            )
        ],
    )
    v_obj_d = disease_view(SYNTH_DISEASE, papers_obj_d, views, layer="open_core", reg=reg)
    assert v_obj_d["n_gene_only_claims"] == 1
    assert [lk["claim_id"] for lk in v_obj_d["gene_only_links"]] == ["PMC9913604.c01"]


def test_score_zero_curated_genetic_edge_does_not_qualify_gene_only(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zero_gene = "ENSG99900000098"
    mixed_gene = "ENSG99900000097"
    for gid, sym in ((zero_gene, "SYNTH_GENE_ZERO"), (mixed_gene, "SYNTH_GENE_MIXED")):
        monkeypatch.setitem(
            reg._seed,
            gid,
            {"id": gid, "type": "gene", "taxon": HUMAN, "name": sym, "synonyms": []},
        )
        reg._get_cache.pop(gid, None)

    build_open_targets_tables(OT_FIXTURE, tmp_path / "tables")
    rows = []
    # SYNTH_GENE_ZERO: only eva at score=0.0 -> must NOT qualify for gene_only_weaker
    # SYNTH_GENE_MIXED: eva at score=0.0 + orphanet at score=0.6 -> only orphanet qualifies
    for i, (gid, sym, src, score) in enumerate(
        (
            (zero_gene, "SYNTH_GENE_ZERO", "eva", 0.0),
            (mixed_gene, "SYNTH_GENE_MIXED", "eva", 0.0),
            (mixed_gene, "SYNTH_GENE_MIXED", "orphanet", 0.6),
        )
    ):
        row = {name: None for name in SCHEMAS["assertions"].names}
        row.update(
            assertion_id=f"z-{i}",
            subject_id=gid,
            subject_type="gene",
            subject_name=sym,
            object_id=SYNTH_DISEASE,
            object_type="disease",
            object_name=SYNTH_DISEASE_NAME,
            relationship_source=src,
            original_source=src,
            aggregator="open_targets",
            release="26.09",
            score=score,
            publication_ids=[],
            source_tier="T0",
            licence="CC-BY 4.0",
            licence_layer="open_core",
        )
        rows.append(row)
    pq.write_table(pa.Table.from_pylist(rows, schema=SCHEMAS["assertions"]), tmp_path / "zero_contrib.parquet")
    compile_edge_views(
        tmp_path / "tables",
        tmp_path / "views",
        combine=["open_core"],
        contributed=[tmp_path / "zero_contrib.parquet"],
    )

    papers_zero = tmp_path / "papers_zero"
    _write_v04_entry(
        papers_zero,
        "PMC9913605",
        contexts=[_ctx("c_none", None, taxon=HUMAN)],
        experiments=[
            {
                "experiment_id": "e_c_none",
                "locator": "Results",
                "assay": RNA_SEQ,
                "design": "controlled_laboratory_experiment",
                "context_id": "c_none",
                "variable": {
                    "action": "knockout",
                    "entity": {"kind": "gene", "id": zero_gene, "label": "SYNTH_GENE_ZERO"},
                    "delivery": {"mode": "in_culture"},
                },
                "reported_n": 6,
                "reported_unit": "animal",
                "data_availability": {"kind": "not_deposited"},
            }
        ],
        claims=[
            _bio_claim(
                "c01",
                {"action": "knockout", "entity": {"kind": "gene", "id": zero_gene, "label": "SYNTH_GENE_ZERO"}},
                "increases",
                {"kind": "measured_outcome", "label": "out"},
                "increase",
                "c_none",
                comparison={"type": "two_group", "comparator": {"label": "WT"}},
            )
        ],
    )
    v_zero = disease_view(SYNTH_DISEASE, papers_zero, tmp_path / "views", layer="open_core", reg=reg)
    assert v_zero["n_gene_only_claims"] == 0
    assert v_zero["gene_only_links"] == []
    assert v_zero["n_excluded_gene_only_claims"] == 1
    assert v_zero["excluded_gene_only_claims"][0]["claim_id"] == "PMC9913605.c01"

    papers_pos = tmp_path / "papers_pos"
    _write_v04_entry(
        papers_pos,
        "PMC9913606",
        contexts=[_ctx("c_none", None, taxon=HUMAN)],
        experiments=[
            {
                "experiment_id": "e_c_none",
                "locator": "Results",
                "assay": RNA_SEQ,
                "design": "controlled_laboratory_experiment",
                "context_id": "c_none",
                "variable": {
                    "action": "knockout",
                    "entity": {"kind": "gene", "id": mixed_gene, "label": "SYNTH_GENE_MIXED"},
                    "delivery": {"mode": "in_culture"},
                },
                "reported_n": 6,
                "reported_unit": "animal",
                "data_availability": {"kind": "not_deposited"},
            }
        ],
        claims=[
            _bio_claim(
                "c01",
                {"action": "knockout", "entity": {"kind": "gene", "id": mixed_gene, "label": "SYNTH_GENE_MIXED"}},
                "increases",
                {"kind": "measured_outcome", "label": "out"},
                "increase",
                "c_none",
                comparison={"type": "two_group", "comparator": {"label": "WT"}},
            )
        ],
    )
    v_pos = disease_view(SYNTH_DISEASE, papers_pos, tmp_path / "views", layer="open_core", reg=reg)
    assert v_pos["n_gene_only_claims"] == 1
    assert v_pos["gene_only_links"][0]["sources"] == ["orphanet"]


def test_gene_only_retraction_and_disputed_marks_on_page_and_map(
    reg: Registry, views: Path, tmp_path: Path
) -> None:
    papers_root = tmp_path / "papers"
    ko_b = {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_MOUSE_B, "label": "Synth_b"}}
    _write_v04_entry(
        papers_root,
        "PMC9913607",
        contexts=[_ctx("c_none", None)],
        claims=[
            _bio_claim(
                "c01",
                ko_b,
                "increases",
                {"kind": "measured_outcome", "label": "out"},
                "increase",
                "c_none",
                comparison={"type": "two_group", "comparator": {"label": "WT"}},
            )
        ],
        retracted=True,
    )
    statuses = {"PMC9913607::PMC9913607.c01": "disputed", "PMC9913607.c01": "disputed"}
    (_, d_doc), = list(
        disease_data([SYNTH_DISEASE], papers_root, views, reg=reg, claim_statuses=statuses)
    )
    schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    assert list(jsonschema.Draft202012Validator(schema).iter_errors(d_doc)) == []
    assert d_doc["gene_only_claims"][0]["claim_status"] == "disputed"
    assert d_doc["gene_only_claims"][0]["paper_retracted"] is True

    page_html = render_disease_page(d_doc)
    go_sec = page_html.split('id="gene-only"', 1)[1].split("</section>", 1)[0].lower()
    assert "disputed" in go_sec and "retracted" in go_sec

    map_sec = web_build._render_gene_only_section(web_build._extract_gene_only_claims([d_doc])).lower()
    assert "disputed" in map_sec and "retracted" in map_sec


def test_two_qualifying_orthologs_count_one_claim_in_headings_and_stats(
    reg: Registry, views: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    two_mouse = "ENSMUSG99900000999"
    monkeypatch.setitem(
        reg._seed,
        two_mouse,
        {"id": two_mouse, "type": "gene", "taxon": MOUSE, "name": "Synth_two", "synonyms": []},
    )
    reg._get_cache.pop(two_mouse, None)
    extra_rels = [
        {
            "subject": two_mouse,
            "predicate": "ortholog_of",
            "object": SYNTH_GENE_A,
            "relation_type": "one2many",
            "cardinality": "1:n",
            "is_high_confidence": True,
            "goc_score": 100.0,
            "source": "Synthetic Test",
            "release": "test",
        },
        {
            "subject": two_mouse,
            "predicate": "ortholog_of",
            "object": SYNTH_GENE_B,
            "relation_type": "one2many",
            "cardinality": "1:n",
            "is_high_confidence": True,
            "goc_score": 100.0,
            "source": "Synthetic Test",
            "release": "test",
        },
    ]
    monkeypatch.setattr(reg, "relations", reg.relations + extra_rels)

    papers_root = tmp_path / "papers"
    _write_v04_entry(
        papers_root,
        "PMC9913608",
        contexts=[_ctx("c_none", None)],
        experiments=[
            {
                "experiment_id": "e_c_none",
                "locator": "Results",
                "assay": RNA_SEQ,
                "design": "controlled_laboratory_experiment",
                "context_id": "c_none",
                "variable": {
                    "action": "knockout",
                    "entity": {"kind": "gene", "id": two_mouse, "label": "Synth_two"},
                    "delivery": {"mode": "in_culture"},
                },
                "reported_n": 6,
                "reported_unit": "animal",
                "data_availability": {"kind": "not_deposited"},
            }
        ],
        claims=[
            _bio_claim(
                "c01",
                {"action": "knockout", "entity": {"kind": "gene", "id": two_mouse, "label": "Synth_two"}},
                "increases",
                {"kind": "measured_outcome", "label": "out"},
                "increase",
                "c_none",
                comparison={"type": "two_group", "comparator": {"label": "WT"}},
            )
        ],
    )

    v = disease_view(SYNTH_DISEASE, papers_root, views, layer="open_core", reg=reg)
    assert v["n_gene_only_claims"] == 1
    assert {lk["human_gene_id"] for lk in v["gene_only_links"]} == {SYNTH_GENE_A, SYNTH_GENE_B}

    export_dir = tmp_path / "export"
    export_site_data([SYNTH_DISEASE], papers_root, views, export_dir, include_share_alike=False, reg=reg)
    d_doc = json.loads((export_dir / f"{SYNTH_DISEASE_RAW}.json").read_text(encoding="utf-8"))
    assert d_doc["stats"]["gene_only_claims"] == 1
    assert len(d_doc["gene_only_claims"]) == 2
    by_gid = {g["gene_id"]: g for g in d_doc["genes"]}
    assert [c["claim_id"] for c in by_gid[SYNTH_GENE_A]["gene_only_linked_claims"]] == ["PMC9913608.c01"]
    assert [c["claim_id"] for c in by_gid[SYNTH_GENE_B]["gene_only_linked_claims"]] == ["PMC9913608.c01"]

    page_html = render_disease_page(d_doc)
    assert "Gene-only claims (no disease on record) (1)</h2>" in page_html

    site_out = tmp_path / "site_out"
    web_build.build_first_slice(export_dir, site_out, repo_root=REPO_ROOT)
    assert "1 gene-only claim &middot;" in (site_out / "desk" / "index.html").read_text(encoding="utf-8")
    map_html = (site_out / "map" / "index.html").read_text(encoding="utf-8")
    assert "Gene-only claims (no disease on record) (1)</h2>" in map_html


def test_gene_only_nonreuse_quote_withheld_and_hostile_fields_escaped_end_to_end(
    reg: Registry, tmp_path: Path
) -> None:
    xss = "<img src=x onerror=alert(1)>'\"</script>"
    secret_quote = "SECRET_QUOTE_TOKEN_136_MUST_NEVER_APPEAR"

    # Inject a hostile symbol into the compiled Open Targets assertions table so it flows through export -> page -> /map/
    build_open_targets_tables(OT_FIXTURE, tmp_path / "tables")
    row = {name: None for name in SCHEMAS["assertions"].names}
    row.update(
        assertion_id="hostile-sym",
        subject_id=SYNTH_GENE_B,
        subject_type="gene",
        subject_name=f"SYNTH_B_{xss}",
        object_id=SYNTH_DISEASE,
        object_type="disease",
        object_name=SYNTH_DISEASE_NAME,
        relationship_source="eva",
        original_source="eva",
        aggregator="open_targets",
        release="26.09",
        score=0.9,
        publication_ids=[],
        source_tier="T0",
        licence="CC-BY 4.0",
        licence_layer="open_core",
    )
    pq.write_table(pa.Table.from_pylist([row], schema=SCHEMAS["assertions"]), tmp_path / "hostile_sym.parquet")
    compile_edge_views(
        tmp_path / "tables",
        tmp_path / "views",
        combine=["open_core"],
        contributed=[tmp_path / "hostile_sym.parquet"],
    )

    papers_root = tmp_path / "papers"
    ko_b = {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_MOUSE_B, "label": "Synth_b"}}
    claims = [
        {
            **_bio_claim(
                f"c01_{xss}",
                ko_b,
                "increases",
                {"kind": "measured_outcome", "label": f"outcome {xss}"},
                "increase",
                "no_dis",
                quote=secret_quote,
                comparison={"type": "two_group", "comparator": {"label": "WT"}},
            ),
            "locator": {"section": f"Sec {xss}", "figure_or_table": f"Fig {xss}", "quote": secret_quote},
        }
    ]
    _write_v04_entry(
        papers_root,
        "PMC9913603",
        contexts=[_ctx("no_dis", None)],
        claims=claims,
        license_str="CC-BY-NC-4.0",
        title=f"Hostile title {xss}",
    )

    export_dir = tmp_path / "export"
    export_site_data([SYNTH_DISEASE], papers_root, tmp_path / "views", export_dir, include_share_alike=False, reg=reg)
    d_path = export_dir / f"{SYNTH_DISEASE_RAW}.json"
    d_doc = json.loads(d_path.read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    assert list(jsonschema.Draft202012Validator(schema).iter_errors(d_doc)) == []

    # Quote must never appear on gene-only rows, and schema must reject quote injection
    assert "quote" not in d_doc["gene_only_claims"][0] and "quote_withheld" not in d_doc["gene_only_claims"][0]
    assert secret_quote not in d_path.read_text(encoding="utf-8")
    bad_doc = json.loads(json.dumps(d_doc))
    bad_doc["gene_only_claims"][0]["quote"] = secret_quote
    assert list(jsonschema.Draft202012Validator(schema).iter_errors(bad_doc))
    stripped = web_build._strip_real_paper_quotes(bad_doc)
    assert "quote" not in stripped["gene_only_claims"][0]

    page_html = render_disease_page(d_doc)
    assert secret_quote not in page_html
    assert "<img src=x onerror=alert(1)>" not in page_html
    assert "&lt;img src=x onerror=alert(1)&gt;" in page_html

    site_out = tmp_path / "site_out"
    web_build.build_first_slice(export_dir, site_out, repo_root=REPO_ROOT)
    map_html = (site_out / "map" / "index.html").read_text(encoding="utf-8")
    desk_html = (site_out / "desk" / "index.html").read_text(encoding="utf-8")
    for html_text in (map_html, desk_html):
        assert secret_quote not in html_text
        assert "<img src=x onerror=alert(1)>" not in html_text
    assert "&lt;img src=x onerror=alert(1)&gt;" in map_html

    # End-to-end _extract_gene_only_claims -> _render_gene_only_section overflow cap + escaping
    many_docs = [
        {
            "disease": {"id": SYNTH_DISEASE, "name": SYNTH_DISEASE_NAME},
            "gene_only_claims": [
                {**d_doc["gene_only_claims"][0], "claim_id": f"PMC9913603.c{i:02d}"}
                for i in range(web_build.MAP_OBSERVED_EDGE_CAP + 5)
            ],
        }
    ]
    extracted = web_build._extract_gene_only_claims(many_docs)
    rendered_sec = web_build._render_gene_only_section(extracted)
    assert "<img src=x onerror=alert(1)>" not in rendered_sec
    assert "&lt;img src=x onerror=alert(1)&gt;" in rendered_sec
    assert f"Showing {web_build.MAP_OBSERVED_EDGE_CAP} of {web_build.MAP_OBSERVED_EDGE_CAP + 5} gene-only claims" in rendered_sec
