"""KAN-290: /map/ UI polish — correlation wording, endpoint modality tags, strain_or_population, and fail-closed evidence preview."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from typing import Any

from fastapi.testclient import TestClient
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(REPO_ROOT))

from a4b._sqlite import sqlite3  # noqa: E402
from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import LAYERS, build_open_targets_tables  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.server import create_app  # noqa: E402
from a4b.server.fts import (  # noqa: E402
    FTS_DB_FILENAME,
    assert_no_quote_fields,
    build_fts_index,
    validate_map_sqlite_no_quotes,
)
from a4b.map_sqlite import MAP_SQLITE_FILENAME  # noqa: E402
from a4b.site import _claim_map_extras, claims_map, claims_map_input, export_site_data  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    HUMAN,
    SYNTH_DISEASE,
    SYNTH_GENE_A,
    SYNTH_GENE_B,
    SYNTH_GENE_C,
    patch_registry_load,
    with_synth_ot_registry,
)
import web.build as web_build  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    patch_registry_load(monkeypatch)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def views(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("kan290_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=list(LAYERS))
    return out / "views"


def _find_node_binary() -> Path | None:
    for cand in (
        shutil.which("node"),
        str(Path.home() / ".conda" / "envs" / "a4b_node" / "bin" / "node"),
    ):
        if cand and Path(cand).is_file():
            return Path(cand)
    return None


def _write_v04_paper(
    papers_root: Path,
    paper_id: str,
    *,
    access_status: str = "open_access_reuse",
    license_str: str | None = "CC-BY-4.0",
    contexts: list[dict[str, Any]],
    experiments: list[dict[str, Any]],
    claims: list[dict[str, Any]],
) -> Path:
    dest = papers_root / paper_id[:7] / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.4", "paper_id": paper_id}
    paper_doc = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmcid": paper_id,
        "title": f"Synthetic KAN-290 paper {paper_id}",
        "year": 2026,
        "journal": "Synthetic Journal",
        "access_status": access_status,
        "license": license_str,
        "retracted": False,
        "provenance": {"contributor": "kan290_test", "agent": "a4b", "model": "none"},
    }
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


def test_map_correlation_wording_modalities_cohort_and_fail_closed_evidence(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    oa_quote = 'XIAP RNA correlated positively with ZBTB38 RNA <script>alert("xss")</script>.'
    nonreuse_quote = "NONREUSE_VERBATIM_QUOTE_MUST_NEVER_LEAK_KAN290"
    closed_quote = "CLOSED_ACCESS_VERBATIM_QUOTE_MUST_NEVER_LEAK_KAN290"

    _write_v04_paper(
        papers_root,
        "PMC9929001",
        access_status="open_access_reuse",
        license_str="CC-BY-4.0",
        contexts=[
            {
                "context_id": "ctx_tcga",
                "taxon": HUMAN,
                "strain_or_population": "Pooled TCGA tumours",
                "anatomy": [],
                "cell_type": [],
                "model_system": "human_in_vivo",
                "sex": "not_reported",
                "age_or_stage": "not_reported",
            }
        ],
        experiments=[
            {
                "experiment_id": "e1",
                "locator": "Figure 2B",
                "assay": "UNRESOLVED:RNA-seq",
                "design": "cross_sectional",
                "context_id": "ctx_tcga",
                "reported_n": "not_reported",
                "reported_unit": "not_reported",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }
        ],
        claims=[
            {
                "claim_id": "c01",
                "subject": {"kind": "rna", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"},
                "predicate": "positively_associated_with",
                "object": {"kind": "rna", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"},
                "direction": "increase",
                "comparison": {"type": "continuous"},
                "context_id": "ctx_tcga",
                "significance": "significant",
                "claim_type": "quantitative_result",
                "asserted_strength": "associational",
                "author_certainty": "demonstrated",
                "backed_by": ["e1"],
                "rests_on": "text",
                "reported_stats": {
                    "pearson_r": 0.64,
                    "p_value": {"value": 0.0001, "relation": "below"},
                    "fold_change": 2.3,
                },
                "locator": {"section": "Results", "figure_or_table": "Fig. 2B", "quote": oa_quote},
            },
            {
                "claim_id": "c02",
                "subject": {"kind": "protein", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"},
                "predicate": "negatively_associated_with",
                "object": {"kind": "protein", "id": SYNTH_GENE_C, "label": "SYNTH_GENE_C"},
                "direction": "decrease",
                "comparison": {"type": "continuous"},
                "context_id": "ctx_tcga",
                "significance": "significant",
                "claim_type": "qualitative_result",
                "asserted_strength": "associational",
                "author_certainty": "demonstrated",
                "backed_by": ["e1"],
                "rests_on": "text",
                "locator": {"section": "Results", "quote": "Protein negative correlation quote."},
            },
            {
                "claim_id": "c03",
                "subject": {"kind": "gene", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"},
                "predicate": "not_associated_with",
                "object": {"kind": "measured_outcome", "label": "overall survival"},
                "direction": "null",
                "comparison": {"type": "continuous"},
                "context_id": "ctx_tcga",
                "significance": "not_significant",
                "claim_type": "qualitative_result",
                "asserted_strength": "associational",
                "author_certainty": "demonstrated",
                "backed_by": ["e1"],
                "rests_on": "text",
                "locator": {"section": "Results", "quote": "Survival null association quote."},
            },
            {
                "claim_id": "c04",
                "subject": {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"},
                "predicate": "increases",
                "object": {"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"},
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "healthy donors"}},
                "context_id": "ctx_tcga",
                "significance": "significant",
                "claim_type": "qualitative_result",
                "asserted_strength": "causal",
                "author_certainty": "demonstrated",
                "backed_by": ["e1"],
                "rests_on": "text",
                "locator": {"section": "Results", "quote": "Causal increase quote."},
            },
        ],
    )

    _write_v04_paper(
        papers_root,
        "PMC9929002",
        access_status="free_to_read_no_reuse",
        license_str="all-rights-reserved",
        contexts=[
            {
                "context_id": "ctx_nr",
                "taxon": HUMAN,
                "strain_or_population": "TCGA Cutaneous melanoma",
                "anatomy": [],
                "cell_type": [],
                "model_system": "human_in_vivo",
                "sex": "not_reported",
                "age_or_stage": "not_reported",
            }
        ],
        experiments=[
            {
                "experiment_id": "e1",
                "locator": "Table 1",
                "assay": "UNRESOLVED:RNA-seq",
                "design": "cross_sectional",
                "context_id": "ctx_nr",
                "reported_n": "not_reported",
                "reported_unit": "not_reported",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }
        ],
        claims=[
            {
                "claim_id": "c01",
                "subject": {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"},
                "predicate": "positively_associated_with",
                "object": {"kind": "rna", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"},
                "direction": "increase",
                "comparison": {"type": "continuous"},
                "context_id": "ctx_nr",
                "significance": "significant",
                "claim_type": "qualitative_result",
                "asserted_strength": "associational",
                "author_certainty": "demonstrated",
                "backed_by": ["e1"],
                "rests_on": "text",
                "locator": {"section": "Results", "figure_or_table": "Table 1", "quote": nonreuse_quote},
            }
        ],
    )

    _write_v04_paper(
        papers_root,
        "PMC9929003",
        access_status="closed_access",
        license_str=None,
        contexts=[
            {
                "context_id": "ctx_cl",
                "taxon": HUMAN,
                "anatomy": [],
                "cell_type": [],
                "model_system": "human_in_vivo",
                "sex": "not_reported",
                "age_or_stage": "not_reported",
            }
        ],
        experiments=[
            {
                "experiment_id": "e1",
                "locator": "Figure 3",
                "assay": "UNRESOLVED:Western blot",
                "design": "controlled_laboratory_experiment",
                "context_id": "ctx_cl",
                "reported_n": "not_reported",
                "reported_unit": "not_reported",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }
        ],
        claims=[
            {
                "claim_id": "c01",
                "subject": {"kind": "protein", "id": SYNTH_GENE_C, "label": "SYNTH_GENE_C"},
                "predicate": "no_effect_on",
                "object": {"kind": "measured_outcome", "label": "apoptosis"},
                "direction": "null",
                "comparison": {"type": "two_group", "comparator": {"label": "vehicle"}},
                "context_id": "ctx_cl",
                "significance": "not_significant",
                "claim_type": "qualitative_result",
                "asserted_strength": "causal",
                "author_certainty": "demonstrated",
                "backed_by": ["e1"],
                "rests_on": "text",
                "locator": {"section": "Results", "quote": closed_quote},
            }
        ],
    )

    exp_dir = tmp_path / "export"
    rel_dir = tmp_path / "release"
    export_site_data([SYNTH_DISEASE], papers_root, views, exp_dir, reg=reg, release_dir=rel_dir)

    # 1. Check claims_map.json & disease export JSON never leak non-reuse / closed-access quotes
    cm_text = (exp_dir / "claims_map.json").read_text(encoding="utf-8")
    dis_text = (exp_dir / "MONDO_9999001.json").read_text(encoding="utf-8")
    for forbidden in (nonreuse_quote, closed_quote):
        assert forbidden not in cm_text
        assert forbidden not in dis_text

    cm_doc = json.loads(cm_text)
    # Verify raw direction filter semantics are preserved
    assoc_links = [lk for lk in cm_doc["links"] if not lk["directed"]]
    assert any(lk["directions"] == ["increase"] for lk in assoc_links)
    assert any(lk["directions"] == ["decrease"] for lk in assoc_links)
    assert any(lk["directions"] == ["null"] for lk in assoc_links)

    # Verify non-reuse / closed-access claims carry quote_withheld and NO quote
    all_claim_recs = [cl for lk in cm_doc["links"] for p in lk["papers"] for cl in p["claims"]]
    nr_cl = next(cl for cl in all_claim_recs if cl["claim_id"] == "PMC9929002.c01")
    cl_cl = next(cl for cl in all_claim_recs if cl["claim_id"] == "PMC9929003.c01")
    oa_cl = next(cl for cl in all_claim_recs if cl["claim_id"] == "PMC9929001.c01")
    assert "quote" not in nr_cl and "quote_withheld" in nr_cl
    assert "quote" not in cl_cl and "quote_withheld" in cl_cl
    assert oa_cl["quote"] == oa_quote

    # 2. Build static site and verify /map/index.html + map/links.json
    site_dir = tmp_path / "dist"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, papers_root=papers_root)

    map_html = (site_dir / "map" / "index.html").read_text(encoding="utf-8")
    links_json_text = (site_dir / "map" / "links.json").read_text(encoding="utf-8")

    # Never leak non-reuse/closed quotes anywhere in site output; OA quote never leaks into links.json
    for forbidden in (nonreuse_quote, closed_quote):
        assert forbidden not in map_html
        assert forbidden not in links_json_text
    assert oa_quote not in links_json_text
    assert '<script>alert("xss")</script>' not in map_html
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in map_html

    # Deliverable 1: Correlation wording on undirected links, causal wording preserved on directed links
    assert "+ positive correlation" in map_html
    assert "- negative correlation" in map_html
    assert "0 no association" in map_html
    assert "<strong>positive correlation</strong>" in map_html
    assert "<strong>negative correlation</strong>" in map_html
    assert "<strong>no association</strong>" in map_html
    # Per-claim direction binding (prevents increase/decrease dictionary swap)
    for cid, expected_dir, forbidden_dir in (
        ("PMC9929001.c01", "positive correlation", "negative correlation"),
        ("PMC9929001.c02", "negative correlation", "positive correlation"),
        ("PMC9929001.c03", "no association", "positive correlation"),
    ):
        li_frag = map_html.split(cid, 1)[1].split("</li>", 1)[0]
        assert f"<strong>{expected_dir}</strong>" in li_frag
        assert f"<strong>{forbidden_dir}</strong>" not in li_frag
    assert "+ increase" in map_html
    assert "<strong>an increase</strong>" in map_html
    assert "0 no change" in map_html
    assert "<strong>no change</strong>" in map_html

    # Deliverable 2: (RNA) and (protein) modality tags surfaced cleanly without breaking node IDs
    assert "<strong>SYNTH_GENE_A</strong> <span class=\"map-mod-tag muted\">(RNA)</span>" in map_html
    assert "<strong>SYNTH_GENE_B</strong> <span class=\"map-mod-tag muted\">(RNA)</span>" in map_html
    assert "<strong>SYNTH_GENE_A</strong> <span class=\"map-mod-tag muted\">(protein)</span>" in map_html
    assert "<strong>SYNTH_GENE_C</strong> <span class=\"map-mod-tag muted\">(protein)</span>" in map_html
    # Plain gene node SYNTH_GENE_B -> overall survival has no (gene) suffix
    assert "<strong>SYNTH_GENE_B</strong> <span class=\"code-id muted\">(ENSG99900000002)</span><span class=\"claim-link-verb\">&harr; is associated with</span><strong>overall survival</strong>" in map_html

    # Deliverable 3: strain_or_population is always surfaced in context when present on claims (without altering claim_key)
    assert "Pooled TCGA tumours \u00b7 human" in map_html
    assert "TCGA Cutaneous melanoma \u00b7 human" in map_html

    # Deliverable 4: Collapsible Evidence <details> with OA quote, locator, and compact reported_stats
    assert '<details class="claim-evidence-details"><summary>Evidence</summary>' in map_html
    assert "Fig. 2B" in map_html
    assert "r = 0.64" in map_html
    assert "p &lt; 0.0001" in map_html
    assert "FC = 2.3" in map_html

    # links.json checks (bind each raw direction to its correlation wording)
    links_doc = json.loads(links_json_text)
    undir_rows = [r for r in links_doc["links"] if r["u"] == 1]
    assert {r["d"] for r in undir_rows} == {"increase", "decrease", "null"}
    assert {r["d"]: r["papers"][0]["c"][0][2] for r in undir_rows} == {
        "increase": "positive correlation",
        "decrease": "negative correlation",
        "null": "no association",
    }
    rna_row = next(r for r in undir_rows if r.get("sm") == "RNA" and r.get("tm") == "RNA")
    assert rna_row["s"] == "SYNTH_GENE_A" and rna_row["t"] == "SYNTH_GENE_B"

    # 3. Verify SQLite, FTS, /api/search, and /api/links (zero quotes + bundle modality + cohort)
    db_path = rel_dir / MAP_SQLITE_FILENAME
    raw_sqlite = db_path.read_bytes()
    for forbidden in (nonreuse_quote, closed_quote, oa_quote):
        assert forbidden.encode("utf-8") not in raw_sqlite

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        validate_map_sqlite_no_quotes(conn)
    finally:
        conn.close()

    bundle_dir = tmp_path / "bundle"
    shutil.copytree(site_dir, bundle_dir / "site")
    (bundle_dir / "map").mkdir()
    shutil.copy2(db_path, bundle_dir / "map" / MAP_SQLITE_FILENAME)
    fts_path = bundle_dir / "map" / FTS_DB_FILENAME
    build_fts_index(bundle_dir / "map" / MAP_SQLITE_FILENAME, fts_path)

    client = TestClient(create_app(bundle_dir, enable_api=True))
    r_search = client.get("/api/search?q=Pooled+TCGA+tumours")
    assert r_search.status_code == 200
    d_search = r_search.json()
    assert_no_quote_fields(d_search)
    for forbidden in (nonreuse_quote, closed_quote, oa_quote):
        assert forbidden not in r_search.text
    assert d_search["links"]

    # FTS correlation wording distinguishes positive vs negative correlation on undirected links
    d_pos = client.get("/api/search?q=positive+correlation").json()
    d_neg = client.get("/api/search?q=negative+correlation").json()
    assert {lk["d"] for lk in d_pos["links"]} == {"increase"}
    assert {lk["d"] for lk in d_neg["links"]} == {"decrease"}

    r_strict = client.get(f"/api/links?node={SYNTH_GENE_A}&view=strict")
    assert r_strict.status_code == 200
    d_strict = r_strict.json()
    assert_no_quote_fields(d_strict)
    for forbidden in (nonreuse_quote, closed_quote, oa_quote):
        assert forbidden not in r_strict.text
    strict_rna_link = next(lk for lk in d_strict["links"] if lk.get("sm") == "RNA" and lk.get("tm") == "RNA")
    assert strict_rna_link["d"] == "increase"
    assert strict_rna_link["papers"][0]["c"][0][2] == "positive correlation"
    assert "Pooled TCGA tumours" in strict_rna_link["ctx"]

    # Bundled gene view merges gene + rna for SYNTH_GENE_A -> (gene / RNA)
    r_gene = client.get(f"/api/links?node={SYNTH_GENE_A}&view=gene")
    assert r_gene.status_code == 200
    d_gene = r_gene.json()
    assert_no_quote_fields(d_gene)
    r_bundle = client.get(f"/api/links?node={SYNTH_GENE_A}&view=bundle")
    assert r_bundle.status_code == 200
    d_bundle = r_bundle.json()
    assert_no_quote_fields(d_bundle)
    bundle_ab = next(lk for lk in d_bundle["links"] if lk["t"] == "SYNTH_GENE_B")
    assert bundle_ab["sm"] == "gene / RNA"
    assert bundle_ab["tm"] == "RNA"
    assert bundle_ab["papers"][0]["c"][0][2] == "positive correlation"


def test_render_claims_map_body_fail_closed_against_tampered_quotes_and_hostile_html() -> None:
    xss = '<script>alert("bad")</script><img src=x onerror=alert(1)>'
    cm = {
        "counts": {"links": 3, "nodes": 2, "edge": 0, "claim": 3, "left_out": 0},
        "authors": "Fixture build",
        "independence_rules": {"different_paper_ids": "two claims of different papers"},
        "nodes": [
            {
                "id": "rna:ENSG00000101966",
                "kind": "gene",
                "kind_label": "gene",
                "key": "ENSG00000101966",
                "label": "XIAP",
                "has_registry_id": True,
                "n_papers": 3,
                "n_claims": 3,
            },
            {
                "id": "rna:ENSG00000177311",
                "kind": "gene",
                "kind_label": "gene",
                "key": "ENSG00000177311",
                "label": "ZBTB38",
                "has_registry_id": True,
                "n_papers": 3,
                "n_claims": 3,
            },
        ],
        "links": [
            {
                "key": json.dumps(["associated_with", [{"node": "rna:ENSG00000101966"}, {"node": "rna:ENSG00000177311"}], {"taxon": HUMAN}, {"type": "continuous"}, []]),
                "source": "rna:ENSG00000101966",
                "target": "rna:ENSG00000177311",
                "directed": False,
                "predicate_family": "associated_with",
                "predicate_family_label": "is associated with",
                "context": {"taxon": HUMAN, "strain_or_population": f"Cohort {xss}"},
                "n_papers": 1,
                "n_claims": 1,
                "directions": ["increase"],
                "directions_agree": True,
                "independence_rule": "different_paper_ids",
                "status": "claim",
                "papers": [
                    {
                        "paper_id": "PMC1111111",
                        "year": 2026,
                        "dataset_ids": None,
                        "access_status": "free_to_read_no_reuse",
                        "claims": [
                            {
                                "claim_id": "PMC1111111.c01",
                                "predicate": "positively_associated_with",
                                "predicate_label": "is positively associated with",
                                "direction": "increase",
                                "direction_label": 'dir <script>alert("dir-xss")</script>',
                                "significance": "significant",
                                "significance_label": "significant",
                                "quote": "TAMPERED_NONREUSE_QUOTE_MUST_NOT_RENDER",
                            }
                        ],
                    }
                ],
            },
            {
                "key": json.dumps(["associated_with", [{"node": "rna:ENSG00000101966"}, {"node": "rna:ENSG00000177311"}], {"taxon": HUMAN}, {"type": "continuous"}, ["withheld"]]),
                "source": "rna:ENSG00000101966",
                "target": "rna:ENSG00000177311",
                "directed": False,
                "predicate_family": "associated_with",
                "predicate_family_label": "is associated with",
                "context": {"taxon": HUMAN},
                "n_papers": 1,
                "n_claims": 1,
                "directions": ["null"],
                "directions_agree": True,
                "independence_rule": "different_paper_ids",
                "status": "claim",
                "papers": [
                    {
                        "paper_id": "PMC2222222",
                        "year": 2026,
                        "dataset_ids": None,
                        "access_status": "open_access_reuse",
                        "claims": [
                            {
                                "claim_id": "PMC2222222.c01",
                                "predicate": "not_associated_with",
                                "predicate_label": "is not associated with",
                                "direction": "custom_dir",
                                "direction_label": 'dir <script>alert("dir-xss")</script>',
                                "significance": "not_significant",
                                "significance_label": "not significant",
                                "quote": "WITHHELD_FLAG_QUOTE_MUST_NOT_RENDER",
                                "quote_withheld": "withheld by gate",
                            }
                        ],
                    }
                ],
            },
            {
                "key": json.dumps(["associated_with", [{"node": "rna:ENSG00000101966"}, {"node": "rna:ENSG00000177311"}], {"taxon": HUMAN}, {"type": "continuous"}, ["missing"]]),
                "source": "rna:ENSG00000101966",
                "target": "rna:ENSG00000177311",
                "directed": False,
                "predicate_family": "associated_with",
                "predicate_family_label": "is associated with",
                "context": {"taxon": HUMAN},
                "n_papers": 1,
                "n_claims": 1,
                "directions": ["decrease"],
                "directions_agree": True,
                "independence_rule": "different_paper_ids",
                "status": "claim",
                "papers": [
                    {
                        "paper_id": "PMC3333333",
                        "year": 2026,
                        "dataset_ids": None,
                        "claims": [
                            {
                                "claim_id": "PMC3333333.c01",
                                "predicate": "negatively_associated_with",
                                "predicate_label": "is negatively associated with",
                                "direction": "decrease",
                                "direction_label": "a decrease",
                                "significance": "significant",
                                "significance_label": "significant",
                                "quote": "MISSING_STATUS_QUOTE_MUST_NOT_RENDER",
                            }
                        ],
                    }
                ],
            },
        ],
        "left_out": [],
    }
    body = web_build._render_claims_map_body(
        {"counts": {"papers_in_export": 3}, "claims_map": cm, "observed_disease_edges": []}
    )
    assert "TAMPERED_NONREUSE_QUOTE_MUST_NOT_RENDER" not in body
    assert "WITHHELD_FLAG_QUOTE_MUST_NOT_RENDER" not in body
    assert "MISSING_STATUS_QUOTE_MUST_NOT_RENDER" not in body
    assert "<script>" not in body
    assert '<script>alert("dir-xss")</script>' not in body
    assert '<strong>dir &lt;script&gt;alert(&quot;dir-xss&quot;)&lt;/script&gt;</strong>' in body
    assert "<img src=x" not in body
    assert "&lt;script&gt;" in body
    assert "(RNA)" in body
    assert "+ positive correlation" in body
    assert "- negative correlation" in body
    assert "0 no association" in body


def test_render_claims_map_body_rejects_nonreuse_paper_even_with_tampered_claim_access_status() -> None:
    cm = {
        "counts": {"links": 1, "nodes": 2, "edge": 0, "claim": 2, "left_out": 0},
        "authors": "Fixture build",
        "independence_rules": {"different_paper_ids": "two claims of different papers"},
        "nodes": [
            {
                "id": "rna:ENSG00000101966",
                "kind": "gene",
                "kind_label": "gene",
                "key": "ENSG00000101966",
                "label": "XIAP",
                "has_registry_id": True,
                "n_papers": 2,
                "n_claims": 2,
            },
            {
                "id": "rna:ENSG00000177311",
                "kind": "gene",
                "kind_label": "gene",
                "key": "ENSG00000177311",
                "label": "ZBTB38",
                "has_registry_id": True,
                "n_papers": 2,
                "n_claims": 2,
            },
        ],
        "links": [
            {
                "key": json.dumps(["associated_with", [{"node": "rna:ENSG00000101966"}, {"node": "rna:ENSG00000177311"}], {"taxon": HUMAN}, {"type": "continuous"}, []]),
                "source": "rna:ENSG00000101966",
                "target": "rna:ENSG00000177311",
                "directed": False,
                "predicate_family": "associated_with",
                "predicate_family_label": "is associated with",
                "context": {"taxon": HUMAN},
                "n_papers": 2,
                "n_claims": 2,
                "directions": ["increase"],
                "directions_agree": True,
                "independence_rule": "different_paper_ids",
                "status": "claim",
                "papers": [
                    {
                        "paper_id": "PMC4444444",
                        "year": 2026,
                        "dataset_ids": None,
                        "access_status": "free_to_read_no_reuse",
                        "claims": [
                            {
                                "claim_id": "PMC4444444.c01",
                                "predicate": "positively_associated_with",
                                "predicate_label": "is positively associated with",
                                "direction": "increase",
                                "direction_label": "an increase",
                                "significance": "significant",
                                "significance_label": "significant",
                                "access_status": "open_access_reuse",
                                "quote": "CONTRADICTORY_NONREUSE_PAPER_QUOTE_MUST_NOT_RENDER",
                            }
                        ],
                    },
                    {
                        "paper_id": "PMC5555555",
                        "year": 2026,
                        "dataset_ids": None,
                        "claims": [
                            {
                                "claim_id": "PMC5555555.c01",
                                "predicate": "positively_associated_with",
                                "predicate_label": "is positively associated with",
                                "direction": "increase",
                                "direction_label": "an increase",
                                "significance": "significant",
                                "significance_label": "significant",
                                "access_status": "open_access_reuse",
                                "quote": "MISSING_PAPER_STATUS_CLAIM_OVERRIDE_MUST_NOT_RENDER",
                            }
                        ],
                    },
                ],
            }
        ],
        "left_out": [],
    }
    body = web_build._render_claims_map_body(
        {"counts": {"papers_in_export": 2}, "claims_map": cm, "observed_disease_edges": []}
    )
    assert "CONTRADICTORY_NONREUSE_PAPER_QUOTE_MUST_NOT_RENDER" not in body
    assert "MISSING_PAPER_STATUS_CLAIM_OVERRIDE_MUST_NOT_RENDER" not in body
    assert "claim-evidence-quote" not in body


def test_js_map_network_and_app_render_correlation_wording_and_modalities(tmp_path: Path) -> None:
    node_bin = _find_node_binary()
    if node_bin is None:
        pytest.skip("Node.js binary not installed on this runner")

    map_js = REPO_ROOT / "web" / "assets" / "map_network.js"
    app_js = REPO_ROOT / "web" / "assets" / "app.js"
    subprocess.run([str(node_bin), "--check", str(map_js)], check=True)
    subprocess.run([str(node_bin), "--check", str(app_js)], check=True)

    graph_payload = {
        "v": 1,
        "meta": {
            "total_nodes": 4,
            "total_links": 3,
            "shown_nodes": 4,
            "shown_links": 3,
            "components": 1,
            "multi_paper_nodes": 1,
            "edges_2plus": 0,
            "truncated": False,
        },
        "nodes": [
            [0, "XIAP", "gene", "ENSG00000101966", 1, 3, 3, 3, 0, 0.0, 0.0, "rna:ENSG00000101966"],
            [1, "ZBTB38", "gene", "ENSG00000177311", 1, 1, 1, 1, 0, 20.0, 0.0, "rna:ENSG00000177311"],
            [2, "TP53", "gene", "ENSG00000141510", 1, 1, 1, 1, 0, -20.0, 0.0, "protein:ENSG00000141510"],
            [3, "BRCA1", "gene", "ENSG00000012048", 1, 1, 1, 1, 0, 0.0, 20.0, "rna:ENSG00000012048"],
        ],
        "links": [
            [0, 1, 0, 0, 0, 1, 1, 1, "is associated with", "papers", ["PMC1"]],
            [0, 2, 0, 1, 1, 1, 1, 1, "decreases", "papers", ["PMC2"]],
            [0, 3, 0, 0, 1, 1, 1, 1, "is associated with", "papers", ["PMC3"]],
        ],
        "papers": [["PMC1", [0, 1]], ["PMC2", [0, 2]], ["PMC3", [0, 3]]],
    }
    layers_payload = {
        "v": 1,
        "summary": {},
        "node_meta": {
            "gene": {
                "0": {"mods": ["gene", "rna"]},
                "1": {"mods": ["rna"]},
                "2": {"mods": ["protein"]},
                "3": {"mods": ["rna"]},
            },
            "bundle": {},
            "bundle_ortholog": {},
        },
        "link_meta": {"gene": {}, "bundle": {}, "bundle_ortholog": {}},
        "concept_groups": [],
    }

    harness = r"""
const fs = require('fs');
const vm = require('vm');
const mapCode = fs.readFileSync(process.argv[2], 'utf8');
const data = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.attrs = {};
    this.style = {};
    this._text = '';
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
  set textContent(v) { this.children = []; this._text = String(v == null ? '' : v); }
  appendChild(ch) { this.children.push(ch); return ch; }
  removeChild(ch) { const i = this.children.indexOf(ch); if (i >= 0) this.children.splice(i, 1); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  click() { (this.listeners.click || []).forEach(fn => fn({ target: this })); }
  getContext() { return { save(){}, restore(){}, setTransform(){}, fillRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, arc(){}, fill(){}, closePath(){}, strokeText(){}, fillText(){}, setLineDash(){}, measureText(s){ return { width: String(s).length * 6 }; } }; }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const out = [];
    const m = sel.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/);
    const walk = (n) => {
      for (const ch of n.children) {
        if (m) {
          const v = ch.getAttribute(m[1]);
          if (m[2] !== undefined ? v === m[2] : v !== null) out.push(ch);
        } else if (sel === 'div.map-conn-card' && ch.tagName === 'DIV' && String(ch.className || '').split(/\s+/).includes('map-conn-card')) {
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
stage.setAttribute('data-graph-gene-src', 'graph_gene.json');
stage.setAttribute('data-map-layers-src', 'map_layers.json');
stage.setAttribute('data-map-default-layer', 'gene');
const staticFallback = new El('div'); staticFallback.setAttribute('data-map-static-fallback', '');
const statusEl = new El('div'); statusEl.setAttribute('data-map-status', '');
const inspector = new El('aside'); inspector.setAttribute('data-map-inspector', '');
const canvas = new El('canvas'); canvas.setAttribute('data-map-canvas', '');
const btnL0 = new El('button'); btnL0.setAttribute('data-map-layer', 'strict');
const btnL1 = new El('button'); btnL1.setAttribute('data-map-layer', 'gene');
[staticFallback, statusEl, inspector, canvas, btnL0, btnL1].forEach(c => stage.appendChild(c));

const sandbox = {
  window: { matchMedia: () => ({ matches: false }), addEventListener: () => {}, location: { protocol: 'https:', hash: '' } },
  document: {
    documentElement: { dataset: { theme: 'light' } },
    createElement: (tag) => new El(tag),
    getElementById: () => null,
    querySelectorAll: (sel) => sel === '[data-map-network]' ? [stage] : [],
    addEventListener: () => {}
  },
  navigator: {},
  fetch: (url) => {
    const s = String(url);
    if (s === '/api/health') {
      return data.apiLinks
        ? Promise.resolve({ ok: true, json: () => Promise.resolve({ api_version: '1', ok: true, build_commit: 'test' }) })
        : Promise.resolve({ ok: false, status: 404 });
    }
    if (s.startsWith('/api/links?') && data.apiLinks) {
      return Promise.resolve({ ok: true, json: () => Promise.resolve(data.apiLinks) });
    }
    if (s === 'graph.json' || s === 'graph_gene.json') return Promise.resolve({ ok: true, json: () => Promise.resolve(data.graph) });
    if (s === 'map_layers.json') return Promise.resolve({ ok: true, json: () => Promise.resolve(data.layers) });
    return Promise.resolve({ ok: false, status: 404 });
  },
  Math, Number, String, Array, Object, Promise, Date, encodeURIComponent, setTimeout, clearTimeout
};
vm.runInNewContext(mapCode, sandbox);
async function settle() { for (let i = 0; i < 12; i++) await new Promise(r => setImmediate(r)); }
setImmediate(async () => {
  await settle();
  inspector.querySelector('[data-map-hub-btn="0"]').click();
  await settle();
  const geneCards = inspector.querySelectorAll('div.map-conn-card').map(c => c.textContent);

  btnL0.click();
  await settle();
  inspector.querySelector('[data-map-hub-btn="0"]').click();
  await settle();
  const strictCards = inspector.querySelectorAll('div.map-conn-card').map(c => c.textContent);

  process.stdout.write(JSON.stringify({ geneCards, strictCards }));
});
"""
    dpath = tmp_path / "kan290_vm_data.json"
    dpath.write_text(json.dumps({"graph": graph_payload, "layers": layers_payload}), encoding="utf-8")
    hpath = tmp_path / "kan290_vm_harness.js"
    hpath.write_text(harness, encoding="utf-8")
    proc = subprocess.run([str(node_bin), str(hpath), str(map_js), str(dpath)], capture_output=True, text=True, check=True)
    res = json.loads(proc.stdout)

    gene_undir = next(c for c in res["geneCards"] if "ZBTB38" in c)
    gene_undir_neg = next(c for c in res["geneCards"] if "BRCA1" in c)
    gene_dir = next(c for c in res["geneCards"] if "TP53" in c)
    assert "XIAP (gene / RNA)" in gene_undir
    assert "ZBTB38 (RNA)" in gene_undir
    assert "+ positive correlation" in gene_undir
    assert "- negative correlation" not in gene_undir
    assert "BRCA1 (RNA)" in gene_undir_neg
    assert "- negative correlation" in gene_undir_neg
    assert "+ positive correlation" not in gene_undir_neg
    assert "TP53 (protein)" in gene_dir
    assert "- decrease" in gene_dir

    strict_undir = next(c for c in res["strictCards"] if "ZBTB38" in c)
    strict_undir_neg = next(c for c in res["strictCards"] if "BRCA1" in c)
    strict_dir = next(c for c in res["strictCards"] if "TP53" in c)
    assert "XIAP (RNA)" in strict_undir
    assert "ZBTB38 (RNA)" in strict_undir
    assert "+ positive correlation" in strict_undir
    assert "BRCA1 (RNA)" in strict_undir_neg
    assert "- negative correlation" in strict_undir_neg
    assert "TP53 (protein)" in strict_dir
    assert "- decrease" in strict_dir

    # Also exercise API-connected rec card rendering (dirMetaFor(dc, !!rec.dir)) for undirected vs directed links
    api_links_payload = {
        "api_version": "1",
        "total": 3,
        "links": [
            {
                "source_id": "rna:ENSG00000101966",
                "s": "XIAP",
                "sk": "ENSG00000101966",
                "sm": "RNA",
                "t": "ZBTB38",
                "tk": "ENSG00000177311",
                "tm": "RNA",
                "p": "is associated with",
                "dir": False,
                "st": "claim",
                "da": True,
                "d": "increase",
                "np": 1,
                "nc": 1,
                "pids": ["PMC1"],
            },
            {
                "source_id": "rna:ENSG00000101966",
                "s": "XIAP",
                "sk": "ENSG00000101966",
                "sm": "RNA",
                "t": "TP53",
                "tk": "ENSG00000141510",
                "tm": "protein",
                "p": "decreases",
                "dir": True,
                "st": "claim",
                "da": True,
                "d": "decrease",
                "np": 1,
                "nc": 1,
                "pids": ["PMC2"],
            },
            {
                "source_id": "rna:ENSG00000101966",
                "s": "XIAP",
                "sk": "ENSG00000101966",
                "sm": "RNA",
                "t": "BRCA1",
                "tk": "ENSG00000012048",
                "tm": "RNA",
                "p": "is associated with",
                "dir": False,
                "st": "claim",
                "da": True,
                "d": "decrease",
                "np": 1,
                "nc": 1,
                "pids": ["PMC3"],
            },
        ],
    }
    api_dpath = tmp_path / "kan290_vm_api_data.json"
    api_dpath.write_text(
        json.dumps({"graph": graph_payload, "layers": layers_payload, "apiLinks": api_links_payload}),
        encoding="utf-8",
    )
    api_proc = subprocess.run([str(node_bin), str(hpath), str(map_js), str(api_dpath)], capture_output=True, text=True, check=True)
    api_res = json.loads(api_proc.stdout)
    api_undir = next(c for c in api_res["geneCards"] if "ZBTB38" in c)
    api_undir_neg = next(c for c in api_res["geneCards"] if "BRCA1" in c)
    api_dir = next(c for c in api_res["geneCards"] if "TP53" in c)
    assert "+ positive correlation" in api_undir
    assert "- negative correlation" in api_undir_neg
    assert "- decrease" in api_dir
    assert "- negative correlation" not in api_dir

    # Also verify app.js buildDynamicRow + buildSearchText on undirected + directed records with raw direction labels
    app_harness = r"""
const fs = require('fs');
const vm = require('vm');
const appCode = fs.readFileSync(process.argv[2], 'utf8');
const linksDoc = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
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
    this.classList = { toggle: () => {}, add: () => {}, remove: () => {}, contains: () => false };
  }
  get firstChild() { return this.children[0] || null; }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this.children.map(c => c.textContent || '').join('');
  }
  set textContent(v) { this.children = []; this._text = String(v == null ? '' : v); }
  appendChild(ch) { this.children.push(ch); return ch; }
  removeChild(ch) { const i = this.children.indexOf(ch); if (i >= 0) this.children.splice(i, 1); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  dispatchEvent(ev) { (this.listeners[ev.type] || []).forEach(fn => fn(ev)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const out = [];
    const m = sel.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/);
    const walk = (n) => {
      for (const ch of n.children) {
        if (m) {
          const v = ch.getAttribute(m[1]);
          if (m[2] !== undefined ? v === m[2] : v !== null) out.push(ch);
        }
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
}
const cmapRoot = new El('section');
cmapRoot.setAttribute('data-claims-map', '');
cmapRoot.setAttribute('data-links-src', 'links.json');
cmapRoot.setAttribute('data-total-links', String(linksDoc.links.length));
const cmapFilter = new El('input'); cmapFilter.id = 'claims-map-filter';
const cmapCount = new El('span'); cmapCount.id = 'claims-map-count';
const cmapEmpty = new El('div'); cmapEmpty.setAttribute('data-cmap-empty', '');
const cmapDynamic = new El('div'); cmapDynamic.setAttribute('data-cmap-dynamic', '');
cmapRoot.appendChild(cmapEmpty);
cmapRoot.appendChild(cmapDynamic);
const sandbox = {
  window: { location: { protocol: 'https:', search: '' }, matchMedia: () => ({ matches: false }), addEventListener: () => {} },
  document: {
    documentElement: { dataset: {} },
    createElement: (t) => new El(t),
    createTextNode: (t) => { const n = new El('#text'); n._text = String(t); return n; },
    getElementById: (id) => id === 'claims-map-filter' ? cmapFilter : (id === 'claims-map-count' ? cmapCount : null),
    querySelector: (sel) => sel === '[data-claims-map]' ? cmapRoot : null,
    querySelectorAll: () => [],
    addEventListener: () => {}
  },
  fetch: (url) => {
    if (String(url) === '/api/health') return Promise.resolve({ ok: false, status: 404 });
    if (String(url) === 'links.json') return Promise.resolve({ ok: true, json: () => Promise.resolve(linksDoc) });
    return Promise.resolve({ ok: false, status: 404 });
  },
  Math, Number, String, Array, Object, Promise, URLSearchParams, setTimeout, clearTimeout
};
vm.runInNewContext(appCode, sandbox);
async function settle() { for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r)); }
setImmediate(async () => {
  await settle();
  cmapFilter.value = 'positive correlation';
  cmapFilter.dispatchEvent({ type: 'input', target: cmapFilter });
  await settle();
  const undirRows = cmapDynamic.children.map(c => c.textContent);
  cmapFilter.value = '+ increase';
  cmapFilter.dispatchEvent({ type: 'input', target: cmapFilter });
  await settle();
  const dirRows = cmapDynamic.children.map(c => c.textContent);
  process.stdout.write(JSON.stringify({ undirRows, dirRows }));
});
"""
    app_links = {
        "v": 1,
        "meta": {"total_links": 2, "indexed_links": 2, "truncated": False},
        "links": [
            {
                "s": "XIAP",
                "sk": "ENSG00000101966",
                "sm": "RNA",
                "t": "ZBTB38",
                "tk": "ENSG00000177311",
                "tm": "RNA",
                "p": "is associated with",
                "dir": False,
                "st": "claim",
                "u": 1,
                "da": True,
                "d": "increase",
                "np": 1,
                "nc": 1,
                "ctx": "Pooled TCGA tumours \u00b7 human",
                "var": "",
                "rule": "two claims of different papers",
                "papers": [
                    {
                        "id": "PMC13344426",
                        "y": 2026,
                        "ds": [],
                        "more_ds": 0,
                        "c": [["PMC13344426.c01", "is positively associated with", "an increase", "significant"]],
                        "more_c": 0,
                    }
                ],
                "more_p": 0,
            },
            {
                "s": "TP53",
                "sk": "ENSG00000141510",
                "sm": "protein",
                "t": "apoptosis",
                "tk": "",
                "p": "increases",
                "dir": True,
                "st": "claim",
                "u": 0,
                "da": True,
                "d": "increase",
                "np": 1,
                "nc": 1,
                "ctx": "human",
                "var": "",
                "rule": "two claims of different papers",
                "papers": [
                    {
                        "id": "PMC13344427",
                        "y": 2026,
                        "ds": [],
                        "more_ds": 0,
                        "c": [["PMC13344427.c01", "increases", "an increase", "significant"]],
                        "more_c": 0,
                    }
                ],
                "more_p": 0,
            },
        ],
    }
    ap_dpath = tmp_path / "kan290_app_data.json"
    ap_dpath.write_text(json.dumps(app_links), encoding="utf-8")
    ap_hpath = tmp_path / "kan290_app_harness.js"
    ap_hpath.write_text(app_harness, encoding="utf-8")
    ap_proc = subprocess.run([str(node_bin), str(ap_hpath), str(app_js), str(ap_dpath)], capture_output=True, text=True, check=True)
    ap_res = json.loads(ap_proc.stdout)
    assert len(ap_res["undirRows"]) == 1
    row_txt = ap_res["undirRows"][0]
    assert "XIAP (RNA)" in row_txt
    assert "ZBTB38 (RNA)" in row_txt
    assert "+ positive correlation" in row_txt
    assert "positive correlation" in row_txt
    assert "an increase" not in row_txt
    assert "Pooled TCGA tumours \u00b7 human" in row_txt
    assert len(ap_res["dirRows"]) == 1
    assert "+ increase" in ap_res["dirRows"][0]
    assert "an increase" in ap_res["dirRows"][0]


def test_fts_undirected_mixed_direction_claims_index_correlation_text(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    """When directions disagree on an undirected link, FTS still matches claims via correlation wording."""
    papers_root = tmp_path / "papers"
    for pid, pred, direction in (
        ("PMC9929011", "positively_associated_with", "increase"),
        ("PMC9929012", "negatively_associated_with", "decrease"),
    ):
        _write_v04_paper(
            papers_root,
            pid,
            contexts=[
                {
                    "context_id": "ctx1",
                    "taxon": HUMAN,
                    "anatomy": [],
                    "cell_type": [],
                    "model_system": "human_in_vivo",
                    "sex": "not_reported",
                    "age_or_stage": "not_reported",
                }
            ],
            experiments=[
                {
                    "experiment_id": "e1",
                    "locator": "Figure 1",
                    "assay": "UNRESOLVED:RNA-seq",
                    "design": "cross_sectional",
                    "context_id": "ctx1",
                    "reported_n": "not_reported",
                    "reported_unit": "not_reported",
                    "data_availability": {"kind": "not_deposited", "accession_or_file": None},
                }
            ],
            claims=[
                {
                    "claim_id": "c01",
                    "subject": {"kind": "rna", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"},
                    "predicate": pred,
                    "object": {"kind": "rna", "id": SYNTH_GENE_C, "label": "SYNTH_GENE_C"},
                    "direction": direction,
                    "comparison": {"type": "continuous"},
                    "context_id": "ctx1",
                    "significance": "significant",
                    "claim_type": "qualitative_result",
                    "asserted_strength": "associational",
                    "author_certainty": "demonstrated",
                    "backed_by": ["e1"],
                    "rests_on": "text",
                    "locator": {"section": "Results"},
                }
            ],
        )

    exp_dir = tmp_path / "export"
    rel_dir = tmp_path / "release"
    export_site_data([SYNTH_DISEASE], papers_root, views, exp_dir, reg=reg, release_dir=rel_dir)
    site_dir = tmp_path / "dist"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, papers_root=papers_root)

    bundle_dir = tmp_path / "bundle"
    shutil.copytree(site_dir, bundle_dir / "site")
    (bundle_dir / "map").mkdir()
    shutil.copy2(rel_dir / MAP_SQLITE_FILENAME, bundle_dir / "map" / MAP_SQLITE_FILENAME)
    build_fts_index(bundle_dir / "map" / MAP_SQLITE_FILENAME, bundle_dir / "map" / FTS_DB_FILENAME)

    client = TestClient(create_app(bundle_dir, enable_api=True))
    d_pos = client.get('/api/search?q="positive correlation"').json()
    assert len(d_pos["links"]) == 1
    assert d_pos["links"][0]["da"] is False
    d_inc = client.get('/api/search?q="an increase"').json()
    assert d_inc["links"] == []


def test_empty_quote_refused_and_perturbation_target_modality_and_cohort_with_disease_state() -> None:
    assert web_build._can_render_claim_quote({"access_status": "open_access_reuse"}, {"quote": ""}) is False
    assert web_build._can_render_claim_quote({"access_status": "open_access_reuse"}, {"quote": "   \t\n "}) is False
    assert web_build._node_modality_suffix(f"perturbation:knockdown rna:{SYNTH_GENE_A}") == "RNA"
    assert web_build._node_modality_suffix(f"perturbation:inhibitor protein:{SYNTH_GENE_C}") == "protein"

    pert_id = f"perturbation:knockdown rna:{SYNTH_GENE_A}"
    out_id = "measured_outcome:cell viability"
    cm = {
        "counts": {"links": 1, "nodes": 2, "edge": 0, "claim": 1, "left_out": 0},
        "authors": "Fixture build",
        "independence_rules": {"different_paper_ids": "two claims of different papers"},
        "nodes": [
            {
                "id": pert_id,
                "kind": "perturbation",
                "kind_label": "perturbation",
                "key": f"knockdown rna:{SYNTH_GENE_A}",
                "label": "knockdown SYNTH_GENE_A",
                "has_registry_id": False,
                "n_papers": 1,
                "n_claims": 1,
            },
            {
                "id": out_id,
                "kind": "measured_outcome",
                "kind_label": "measured outcome",
                "key": "cell viability",
                "label": "cell viability",
                "has_registry_id": False,
                "n_papers": 1,
                "n_claims": 1,
            },
        ],
        "links": [
            {
                "key": json.dumps(["increases", [{"node": pert_id}, {"node": out_id}], {"taxon": HUMAN, "disease": [SYNTH_DISEASE]}, {"type": "two_group"}, []]),
                "source": pert_id,
                "target": out_id,
                "directed": True,
                "predicate_family": "increases",
                "predicate_family_label": "increases",
                "context": {
                    "taxon": HUMAN,
                    "disease": [SYNTH_DISEASE],
                    "strain_or_population": ["Cohort A", "Cohort B"],
                },
                "n_papers": 1,
                "n_claims": 1,
                "directions": ["increase"],
                "directions_agree": True,
                "independence_rule": "different_paper_ids",
                "status": "claim",
                "papers": [
                    {
                        "paper_id": "PMC6666666",
                        "year": 2026,
                        "dataset_ids": None,
                        "access_status": "open_access_reuse",
                        "claims": [
                            {
                                "claim_id": "PMC6666666.c01",
                                "predicate": "increases",
                                "predicate_label": "increases",
                                "direction": "increase",
                                "direction_label": "an increase",
                                "significance": "significant",
                                "significance_label": "significant",
                                "reported_stats": {"p_value": 0.01},
                                "quote": "   \t  ",
                            }
                        ],
                    }
                ],
            }
        ],
        "left_out": [],
    }
    body = web_build._render_claims_map_body(
        {"counts": {"papers_in_export": 1}, "claims_map": cm, "observed_disease_edges": []}
    )
    assert '<details class="claim-evidence-details"><summary>Evidence</summary>' in body
    assert "p = 0.01" in body
    assert "claim-evidence-quote" not in body
    assert '<strong>knockdown SYNTH_GENE_A</strong> <span class="map-mod-tag muted">(RNA)</span>' in body
    assert "Cohort A, Cohort B" in body


def test_nonreuse_quote_gated_in_export_pipeline_and_site_layers(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    nonreuse_quote = "NONREUSE_PIPELINE_GATE_QUOTE_KAN290"
    _write_v04_paper(
        papers_root,
        "PMC9929021",
        access_status="free_to_read_no_reuse",
        license_str="all-rights-reserved",
        contexts=[
            {
                "context_id": "ctx1",
                "taxon": HUMAN,
                "anatomy": [],
                "cell_type": [],
                "model_system": "human_in_vivo",
                "sex": "not_reported",
                "age_or_stage": "not_reported",
            }
        ],
        experiments=[
            {
                "experiment_id": "e1",
                "locator": "Figure 1",
                "assay": "UNRESOLVED:RNA-seq",
                "design": "cross_sectional",
                "context_id": "ctx1",
                "reported_n": "not_reported",
                "reported_unit": "not_reported",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }
        ],
        claims=[
            {
                "claim_id": "c01",
                "subject": {"kind": "rna", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"},
                "predicate": "positively_associated_with",
                "object": {"kind": "rna", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"},
                "direction": "increase",
                "comparison": {"type": "continuous"},
                "context_id": "ctx1",
                "significance": "significant",
                "claim_type": "qualitative_result",
                "asserted_strength": "associational",
                "author_certainty": "demonstrated",
                "backed_by": ["e1"],
                "rests_on": "text",
                "locator": {"section": "Results", "figure_or_table": "Fig. 1", "quote": nonreuse_quote},
            }
        ],
    )

    # Full export_site_data + build_first_slice pipeline must never publish the non-reuse quote
    exp_dir = tmp_path / "export"
    rel_dir = tmp_path / "release"
    export_site_data([SYNTH_DISEASE], papers_root, views, exp_dir, reg=reg, release_dir=rel_dir)
    site_dir = tmp_path / "dist"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, papers_root=papers_root)

    cm_text = (exp_dir / "claims_map.json").read_text(encoding="utf-8")
    map_html = (site_dir / "map" / "index.html").read_text(encoding="utf-8")
    assert nonreuse_quote not in cm_text
    assert nonreuse_quote not in map_html
    assert "claim-evidence-quote" not in map_html

    # Layer 1 (_claims_map_rows_and_years via claims_map_input): quote must be stripped and quote_withheld set (kills s2)
    rows, years, left_out = claims_map_input(papers_root, reg)
    assert len(rows) == 1
    nr_row = rows[0]
    assert "quote" not in nr_row
    assert "quote_withheld" in nr_row

    # Layer 2 (claims_map / _claim_map_extras): even if a caller passes a non-reuse row still carrying quote,
    # access_status check must block quote from claims_map.json and rendered /map/ body (kills s1)
    tampered_row = dict(nr_row)
    tampered_row.pop("quote_withheld", None)
    tampered_row["quote"] = nonreuse_quote
    tampered_extras = _claim_map_extras(tampered_row)
    assert "quote" not in tampered_extras and "quote_withheld" in tampered_extras

    cm_tampered = claims_map([tampered_row], years, left_out, reg)
    assert nonreuse_quote not in json.dumps(cm_tampered)
    tampered_claim = cm_tampered["links"][0]["papers"][0]["claims"][0]
    assert "quote" not in tampered_claim and "quote_withheld" in tampered_claim
    tampered_body = web_build._render_claims_map_body(
        {"counts": {"papers_in_export": 1}, "claims_map": cm_tampered, "observed_disease_edges": []}
    )
    assert nonreuse_quote not in tampered_body
