"""KAN-237: Claims map post-processing (L1 gene-unified, L2/L3 cross-context bundles, Axis 3 reconciliation)."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import shutil
import socket
import sqlite3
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

from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.map_postprocess import (  # noqa: E402
    BLOCKLIST_TERMS,
    canonicalize_surface_label,
    is_blocklisted_or_short,
    load_map_aliases,
    postprocess_claims_map,
    validate_map_aliases_doc,
)
from a4b.map_sqlite import MAP_SQLITE_FILENAME, MAP_SQLITE_SCHEMA_VERSION, build_map_sqlite_release  # noqa: E402
from a4b.normaliser import read_entry  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.server import create_app  # noqa: E402
from a4b.server.fts import assert_no_quote_fields, query_node_links, validate_map_sqlite_no_quotes  # noqa: E402
from a4b.site import _claims_map_rows_and_years, claims_map, export_site_data  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    HUMAN,
    SYNTH_DISEASE,
    SYNTH_GENE_A,
    SYNTH_GENE_B,
    patch_registry_load,
    with_synth_ot_registry,
)
import web.build as web_build  # noqa: E402
import web.map_network as map_network  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
MOUSE = "NCBITaxon:10090"

# Real Ensembl IDs present in registry_v1.sqlite for falsification & ortholog tests
ZBTB38_MM = "ENSMUSG00000040433"
BCL2_MM = "ENSMUSG00000057329"
SMURF1_HS = "ENSG00000198742"
ULK1_HS = "ENSG00000177169"
IL6_HS = "ENSG00000136244"
GATA3_HS = "ENSG00000107485"
C1ORF198_HS = "ENSG00000119280"
SEPTIN2_HS = "ENSG00000168385"
TSC2_HS = "ENSG00000103197"
TSC2_MM = "ENSMUSG00000002496"
CXCL8_HS = "ENSG00000169429"
GZMB_HS = "ENSG00000100453"
GZMB_MM = "ENSMUSG00000015437"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    patch_registry_load(monkeypatch)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def views(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("kan237_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=["open_core", "share_alike"])
    return out / "views"


def _write_v04_paper(
    papers_root: Path,
    paper_id: str,
    *,
    contexts: list[dict[str, Any]],
    experiments: list[dict[str, Any]],
    claims: list[dict[str, Any]],
    access_status: str = "open_access_reuse",
    license_str: str = "CC-BY-4.0",
) -> Path:
    shard = paper_id[:7]
    dest = papers_root / shard / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.4", "paper_id": paper_id}
    paper_doc = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmid": "99990001",
        "pmcid": paper_id,
        "doi": f"10.1234/test.{paper_id.lower()}",
        "title": f"Synthetic study {paper_id}",
        "year": 2025,
        "journal": "Journal of Synthetic Biology",
        "access_status": access_status,
        "license": license_str,
        "retracted": False,
        "provenance": {
            "contributor": "test_contrib",
            "agent": "test-agent",
            "model": "test-model",
        },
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


def _find_node_binary() -> Path | None:
    on_path = shutil.which("node")
    if on_path:
        return Path(on_path)
    candidate = Path(sys.executable).resolve().parents[2] / "a4b_node" / "bin" / "node"
    if candidate.is_file():
        return candidate
    return None


# ---------------------------------------------------------------- 1. Blocklist & false-merge falsification


def test_axis3_blocklist_short_tokens_and_alias_governance() -> None:
    # Blocklisted comparators & <=4-char tokens never normalize into shared concepts
    for blocked in ("control", "WT", "wild-type", "vehicle", "er", "alt", "ast", "akt", "ros", "os"):
        assert is_blocklisted_or_short(blocked)

    assert "control" in BLOCKLIST_TERMS
    assert canonicalize_surface_label("control") == "control"
    assert canonicalize_surface_label("WT") == "wt"
    assert canonicalize_surface_label("vehicle") == "vehicle"

    # Edit-distance-1 clinical/assay distinctions MUST remain distinct
    assert canonicalize_surface_label("serum ALT level") == "serum alt level"
    assert canonicalize_surface_label("serum ALT levels") == "serum alt level"
    assert canonicalize_surface_label("serum AST level") == "serum ast level"
    assert canonicalize_surface_label("serum AST levels") == "serum ast level"
    assert canonicalize_surface_label("serum ALT level") != canonicalize_surface_label("serum AST level")

    assert canonicalize_surface_label("IL-12") == "il-12"
    assert canonicalize_surface_label("IL-15") == "il-15"
    assert canonicalize_surface_label("IL-12") != canonicalize_surface_label("IL-15")

    assert canonicalize_surface_label("S-phase cell population") == "s phase cell population"
    assert canonicalize_surface_label("S phase cell population") == "s phase cell population"
    assert canonicalize_surface_label("G2/M cell fraction") == "g2 m cell fraction"
    assert canonicalize_surface_label("S-phase cell population") != canonicalize_surface_label("G2/M cell fraction")

    # UK/US spelling folds deterministically
    assert canonicalize_surface_label("tumour volume") == "tumor volume"
    assert canonicalize_surface_label("tumour growth") == "tumor growth"

    # Repository registry/map_aliases.yaml validates cleanly (only explicitly approved aliases)
    aliases = load_map_aliases(REPO_ROOT)
    assert aliases[("measured_outcome", "mda content")] == "malondialdehyde content"
    assert aliases[("measured_outcome", "overall survival (os)")] == "overall survival"
    assert ("measured_outcome", "cell survival") not in aliases
    assert ("measured_outcome", "ros level") not in aliases

    # Reject unsafe alias files in CI validation
    for bad_entry in (
        {"canonical": "control", "kind": "measured_outcome", "synonyms": ["vehicle"]},
        {"canonical": "overall survival", "kind": "measured_outcome", "synonyms": ["os"]},
        {"canonical": "serum alt level", "kind": "gene", "synonyms": ["serum alanine aminotransferase"]},
    ):
        with pytest.raises(ValueError):
            validate_map_aliases_doc({"schema_version": "0.1", "aliases": [bad_entry]})

    with pytest.raises(ValueError, match="edit-distance 1"):
        validate_map_aliases_doc(
            {
                "schema_version": "0.1",
                "aliases": [
                    {"canonical": "serum alt level", "kind": "measured_outcome", "synonyms": ["alanine transaminase"]},
                    {"canonical": "serum ast level", "kind": "measured_outcome", "synonyms": ["aspartate transaminase"]},
                ],
            }
        )

    with pytest.raises(ValueError, match="edit-distance 1"):
        validate_map_aliases_doc(
            {
                "schema_version": "0.1",
                "aliases": [
                    {"canonical": "serum alt level", "kind": "measured_outcome", "synonyms": ["alanine transaminase"]},
                    {"canonical": "liver enzyme panel", "kind": "measured_outcome", "synonyms": ["serum ast level"]},
                ],
            }
        )


def test_axis3_concept_group_keeps_separate_nodes_and_refuses_false_merges(reg: Registry) -> None:
    cm_fake: dict[str, Any] = {
        "schema_version": "0.1",
        "counts": {"claims": 6, "nodes": 8, "links": 4, "edge": 0, "claim": 4, "left_out": 0},
        "nodes": [
            {"id": "measured_outcome:serum alt level", "kind": "measured_outcome", "kind_label": "measured outcome", "key": "serum alt level", "label": "serum ALT level", "has_registry_id": False, "n_claims": 1, "n_papers": 1},
            {"id": "measured_outcome:serum ast levels", "kind": "measured_outcome", "kind_label": "measured outcome", "key": "serum ast levels", "label": "serum AST levels", "has_registry_id": False, "n_claims": 1, "n_papers": 1},
            {"id": "measured_outcome:tumour volume", "kind": "measured_outcome", "kind_label": "measured outcome", "key": "tumour volume", "label": "tumour volume", "has_registry_id": False, "n_claims": 1, "n_papers": 1},
            {"id": "measured_outcome:tumor volume", "kind": "measured_outcome", "kind_label": "measured outcome", "key": "tumor volume", "label": "tumor volume", "has_registry_id": False, "n_claims": 1, "n_papers": 1},
            {"id": "measured_outcome:cell proliferation", "kind": "measured_outcome", "kind_label": "measured outcome", "key": "cell proliferation", "label": "cell proliferation", "has_registry_id": False, "n_claims": 1, "n_papers": 1},
            {"id": "pathway_or_process:cell proliferation", "kind": "other", "kind_label": "pathway or process", "key": "cell proliferation", "label": "cell proliferation", "has_registry_id": False, "n_claims": 1, "n_papers": 1},
            {"id": "measured_outcome:control", "kind": "measured_outcome", "kind_label": "measured outcome", "key": "control", "label": "control", "has_registry_id": False, "n_claims": 1, "n_papers": 1},
            {"id": "measured_outcome:wt", "kind": "measured_outcome", "kind_label": "measured outcome", "key": "wt", "label": "WT", "has_registry_id": False, "n_claims": 1, "n_papers": 1},
        ],
        "links": [],
        "left_out": [],
    }
    pp = postprocess_claims_map(cm_fake, reg=reg, repo_root=REPO_ROOT)
    l2_ids = {n["id"] for n in pp["layers"]["L2"]["nodes"]}
    assert "measured_outcome:serum alt level" in l2_ids
    assert "measured_outcome:serum ast level" in l2_ids
    assert "measured_outcome:tumor volume" in l2_ids
    assert "measured_outcome:tumour volume" not in l2_ids
    # Ruling #4: measured_outcome and pathway_or_process stay SEPARATE nodes on canvas even in L2
    assert "measured_outcome:cell proliferation" in l2_ids
    assert "pathway_or_process:cell proliferation" in l2_ids
    # Blocklist terms never merge
    assert "measured_outcome:control" in l2_ids
    assert "measured_outcome:wt" in l2_ids
    # Concept group connects them for search/inspector only
    cgs = pp["concept_groups"]["groups"]
    assert len(cgs) == 1
    assert cgs[0]["canonical_label"] == "cell proliferation"
    assert {m["node_id"] for m in cgs[0]["members"]} == {
        "measured_outcome:cell proliferation",
        "pathway_or_process:cell proliferation",
    }


# ---------------------------------------------------------------- 2. Modality & PTM conflict preservation


def test_axis1_modality_and_ptm_conflict_preservation_and_perturbation_distinctness(
    tmp_path: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"

    def _ctx(cid: str, taxon: str) -> dict[str, Any]:
        return {
            "context_id": cid,
            "taxon": taxon,
            "anatomy": [],
            "cell_type": [],
            "model_system": "animal_primary_ex_vivo" if taxon == MOUSE else "human_cell_line",
            "sex": "not_reported",
            "age_or_stage": "not_reported",
        }

    def _exp(eid: str, cid: str) -> dict[str, Any]:
        return {
            "experiment_id": eid,
            "locator": "Figure 1",
            "assay": "UNRESOLVED:Western blot",
            "design": "controlled_laboratory_experiment",
            "context_id": cid,
            "reported_n": "3",
            "reported_unit": "independent_culture",
            "data_availability": {"kind": "not_deposited", "accession_or_file": None},
        }

    def _claim(
        cid: str,
        subj: dict[str, Any],
        pred: str,
        direction: str,
        obj: dict[str, Any],
        ctx_id: str,
        exp_id: str,
        comp_lbl: str = "control",
    ) -> dict[str, Any]:
        return {
            "claim_id": cid,
            "subject": subj,
            "predicate": pred,
            "object": obj,
            "direction": direction,
            "comparison": {"type": "two_group", "comparator": {"label": comp_lbl}},
            "context_id": ctx_id,
            "significance": "significant" if direction != "null" else "not_significant",
            "claim_type": "qualitative_result",
            "asserted_strength": "causal",
            "author_certainty": "demonstrated",
            "backed_by": [exp_id],
            "rests_on": "text",
            "locator": {"section": "Results", "quote": f"Synthetic claim {cid}."},
        }

    # PMC13344426-like: Zbtb38 KO decreases Bcl-2 protein, no_effect_on Bcl-2 rna
    _write_v04_paper(
        papers_root,
        "PMC13344426",
        contexts=[_ctx("esc", MOUSE)],
        experiments=[_exp("e1", "esc")],
        claims=[
            _claim(
                "Z26.c090",
                {"action": "knockout", "entity": {"kind": "gene", "label": "Zbtb38", "id": ZBTB38_MM}},
                "decreases",
                "decrease",
                {"kind": "protein", "label": "Bcl-2", "id": BCL2_MM},
                "esc",
                "e1",
            ),
            _claim(
                "Z26.c108",
                {"action": "knockout", "entity": {"kind": "gene", "label": "Zbtb38", "id": ZBTB38_MM}},
                "no_effect_on",
                "null",
                {"kind": "rna", "label": "Bcl-2", "id": BCL2_MM},
                "esc",
                "e1",
            ),
        ],
    )

    # PMC13719796-like: SMURF1 KD alters Ulk1 protein, no_effect_on Ulk1 rna
    _write_v04_paper(
        papers_root,
        "PMC13719796",
        contexts=[_ctx("ctx_hep", HUMAN)],
        experiments=[_exp("e1", "ctx_hep")],
        claims=[
            _claim(
                "c20",
                {"action": "knockdown", "entity": {"kind": "gene", "label": "SMURF1", "id": SMURF1_HS}},
                "increases",
                "increase",
                {"kind": "protein", "label": "Ulk1", "id": ULK1_HS},
                "ctx_hep",
                "e1",
            ),
            _claim(
                "c22",
                {"action": "knockdown", "entity": {"kind": "gene", "label": "SMURF1", "id": SMURF1_HS}},
                "no_effect_on",
                "null",
                {"kind": "rna", "label": "Ulk1", "id": ULK1_HS},
                "ctx_hep",
                "e1",
            ),
        ],
    )

    # PMC5996926-like: IL-6 treatment increases GATA3 rna, no_effect_on GATA3 protein
    _write_v04_paper(
        papers_root,
        "PMC5996926",
        contexts=[_ctx("ctx_cd8", HUMAN)],
        experiments=[_exp("e1", "ctx_cd8")],
        claims=[
            _claim(
                "c53",
                {"action": "treatment", "entity": {"kind": "protein", "label": "IL-6", "id": IL6_HS}},
                "increases",
                "increase",
                {"kind": "rna", "label": "GATA3", "id": GATA3_HS},
                "ctx_cd8",
                "e1",
            ),
            _claim(
                "c54",
                {"action": "treatment", "entity": {"kind": "protein", "label": "IL-6", "id": IL6_HS}},
                "no_effect_on",
                "null",
                {"kind": "protein", "label": "GATA3", "id": GATA3_HS},
                "ctx_cd8",
                "e1",
            ),
        ],
    )

    # PMC13824180-like: C1orf198 KD decreases total rna+protein Septin2, increases ubiquitinated Septin2
    # Plus distinct perturbation target modalities (knockdown gene:X vs knockdown rna:X)
    _write_v04_paper(
        papers_root,
        "PMC13824180",
        contexts=[_ctx("ctx_sw", HUMAN)],
        experiments=[_exp("e1", "ctx_sw")],
        claims=[
            _claim(
                "c52",
                {"action": "knockdown", "entity": {"kind": "gene", "label": "C1orf198", "id": C1ORF198_HS}},
                "decreases",
                "decrease",
                {"kind": "rna", "label": "Septin2", "id": SEPTIN2_HS},
                "ctx_sw",
                "e1",
            ),
            _claim(
                "c53",
                {"action": "knockdown", "entity": {"kind": "gene", "label": "C1orf198", "id": C1ORF198_HS}},
                "decreases",
                "decrease",
                {"kind": "protein", "label": "Septin2", "id": SEPTIN2_HS},
                "ctx_sw",
                "e1",
            ),
            _claim(
                "c56",
                {"action": "knockdown", "entity": {"kind": "gene", "label": "C1orf198", "id": C1ORF198_HS}},
                "increases",
                "increase",
                {
                    "kind": "protein",
                    "label": "Septin2",
                    "id": SEPTIN2_HS,
                    "form": {"modifications": [{"type": "ubiquitination"}]},
                },
                "ctx_sw",
                "e1",
            ),
            _claim(
                "c99",
                {"action": "knockdown", "entity": {"kind": "rna", "label": "C1orf198", "id": C1ORF198_HS}},
                "decreases",
                "decrease",
                {"kind": "protein", "label": "Septin2", "id": SEPTIN2_HS},
                "ctx_sw",
                "e1",
            ),
        ],
    )

    entries = [read_entry(p.parent, reg, REPO_ROOT) for p in sorted(papers_root.rglob("paper.yaml"))]
    for p in sorted(papers_root.rglob("paper.yaml")):
        assert validate_entry(p.parent, reg=reg) == []
    rows, years, left_out = _claims_map_rows_and_years(entries, [])
    cm = claims_map(rows, years, left_out, reg)
    assert cm["counts"]["edge"] == 0

    pp = postprocess_claims_map(cm, reg=reg, repo_root=REPO_ROOT)
    l1_links = pp["layers"]["L1"]["links"]
    l2_links = pp["layers"]["L2"]["links"]

    # mRNA vs protein null-vs-effect pairs in L1
    for target_id in (f"gene:{BCL2_MM}", f"gene:{ULK1_HS}", f"gene:{GATA3_HS}"):
        hits = [b for b in l1_links if b["target"] == target_id]
        assert len(hits) == 1
        b = hits[0]
        assert b["modality_discordant"] is True
        assert b["directions_agree"] is False
        assert b["cross_modality_consistent"] is False
        assert b["has_strict_edge"] is False
        assert b["status"] != "edge"

    # Ruling #2: perturbation target modalities remain DISTINCT in L1, grouped in L2
    l1_node_ids = {n["id"] for n in pp["layers"]["L1"]["nodes"]}
    assert f"perturbation:knockdown gene:{C1ORF198_HS}" in l1_node_ids
    assert f"perturbation:knockdown rna:{C1ORF198_HS}" in l1_node_ids
    l2_node_ids = {n["id"] for n in pp["layers"]["L2"]["nodes"]}
    assert f"perturbation:knockdown gene:{C1ORF198_HS}" in l2_node_ids
    assert f"perturbation:knockdown rna:{C1ORF198_HS}" not in l2_node_ids

    # PMC13824180 in L1: total (c52+c53) and ubiquitinated (c56) stay separate because form is preserved,
    # both are flagged form_discordant=True, and neither is status="edge"
    septin_l1 = [
        b
        for b in l1_links
        if b["source"] == f"perturbation:knockdown gene:{C1ORF198_HS}" and b["target"] == f"gene:{SEPTIN2_HS}"
    ]
    assert len(septin_l1) == 2
    assert all(b["form_discordant"] is True for b in septin_l1)
    assert all(b["has_strict_edge"] is False and b["status"] != "edge" for b in septin_l1)

    # In L2, total + ubiquitinated collapse into one bundle with form_discordant=True, directions_agree=False
    septin_l2 = [
        b
        for b in l2_links
        if b["source"] == f"perturbation:knockdown gene:{C1ORF198_HS}" and b["target"] == f"gene:{SEPTIN2_HS}"
    ]
    assert len(septin_l2) == 1
    assert septin_l2[0]["form_discordant"] is True
    assert septin_l2[0]["directions_agree"] is False
    assert septin_l2[0]["context_agreement"] == "context_divergent"
    assert septin_l2[0]["has_strict_edge"] is False
    assert septin_l2[0]["bundle_status"] == "related_across_contexts"


# ---------------------------------------------------------------- 3. No fake edge promotion & 1:1 orthologs


def test_axis2_no_fake_edge_promotion_and_strict_1to1_orthologs(
    tmp_path: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"

    def _mk_paper(pid: str, taxon: str, cell_line: dict[str, Any] | None, claims: list[dict[str, Any]]) -> None:
        _write_v04_paper(
            papers_root,
            pid,
            contexts=[
                {
                    "context_id": "c1",
                    "taxon": taxon,
                    "anatomy": [],
                    "cell_type": [],
                    **({"cell_line": cell_line} if cell_line is not None else {}),
                    "model_system": "human_cell_line" if (cell_line or taxon == HUMAN) else "animal_in_vivo",
                    "sex": "not_reported",
                    "age_or_stage": "not_reported",
                }
            ],
            experiments=[
                {
                    "experiment_id": "e1",
                    "locator": "Figure 2",
                    "assay": "UNRESOLVED:RT-qPCR",
                    "design": "controlled_laboratory_experiment",
                    "context_id": "c1",
                    "reported_n": "3",
                    "reported_unit": "independent_culture",
                    "data_availability": {"kind": "not_deposited", "accession_or_file": None},
                }
            ],
            claims=claims,
        )

    def _cl(cid: str, subj: dict[str, Any], pred: str, direction: str, obj: dict[str, Any]) -> dict[str, Any]:
        return {
            "claim_id": cid,
            "subject": subj,
            "predicate": pred,
            "object": obj,
            "direction": direction,
            "comparison": {"type": "two_group", "comparator": {"label": "WT"}},
            "context_id": "c1",
            "significance": "significant" if direction != "null" else "not_significant",
            "claim_type": "qualitative_result",
            "asserted_strength": "causal",
            "author_certainty": "demonstrated",
            "backed_by": ["e1"],
            "rests_on": "text",
            "locator": {"section": "Results", "quote": f"Claim {cid}."},
        }

    # PMC4041451-like & PMC7303179-like: TSC2 mutation -> TSC2 in two different cell lines (context_divergent)
    _mk_paper(
        "PMC4041451",
        HUMAN,
        {"kind": "cell_line", "label": "SCC131"},
        [
            _cl(
                "c01",
                {"action": "mutation", "entity": {"kind": "gene", "label": "TSC2", "id": TSC2_HS}, "detail": "missense variant A"},
                "increases",
                "increase",
                {"kind": "protein", "label": "TSC2", "id": TSC2_HS},
            )
        ],
    )
    _mk_paper(
        "PMC7303179",
        HUMAN,
        {"kind": "cell_line", "label": "3H9-1B1"},
        [
            _cl(
                "c01",
                {"action": "mutation", "entity": {"kind": "gene", "label": "TSC2", "id": TSC2_HS}, "detail": "missense variant B"},
                "decreases",
                "decrease",
                {"kind": "protein", "label": "TSC2", "id": TSC2_HS},
            )
        ],
    )
    # PMC13655142-like: within-paper multi-modality CXCL8 increase (must NOT promote to edge)
    _mk_paper(
        "PMC13655142",
        HUMAN,
        {"kind": "cell_line", "label": "MCF7"},
        [
            _cl(
                "c01",
                {"action": "treatment", "entity": {"kind": "chemical", "label": "doxorubicin", "id": "CHEBI:28748"}},
                "increases",
                "increase",
                {"kind": "rna", "label": "CXCL8", "id": CXCL8_HS},
            ),
            _cl(
                "c02",
                {"action": "treatment", "entity": {"kind": "chemical", "label": "doxorubicin", "id": "CHEBI:28748"}},
                "increases",
                "increase",
                {"kind": "protein", "label": "CXCL8", "id": CXCL8_HS},
            ),
        ],
    )
    # Mouse 1:1 ortholog (Tsc2 -> TSC2) vs 1:n paralog (mouse Gzmb -> must NOT bridge)
    _mk_paper(
        "PMC8880001",
        MOUSE,
        None,
        [
            _cl(
                "c01",
                {"action": "mutation", "entity": {"kind": "gene", "label": "Tsc2", "id": TSC2_MM}, "detail": "mouse missense variant"},
                "no_effect_on",
                "null",
                {"kind": "protein", "label": "Tsc2", "id": TSC2_MM},
            ),
            _cl(
                "c02",
                {"action": "knockout", "entity": {"kind": "gene", "label": "Tsc2", "id": TSC2_MM}},
                "decreases",
                "decrease",
                {"kind": "protein", "label": "Gzmb", "id": GZMB_MM},
            ),
        ],
    )
    _mk_paper(
        "PMC8880002",
        HUMAN,
        None,
        [
            _cl(
                "c01",
                {"action": "knockout", "entity": {"kind": "gene", "label": "TSC2", "id": TSC2_HS}},
                "decreases",
                "decrease",
                {"kind": "protein", "label": "GZMB", "id": GZMB_HS},
            ),
        ],
    )

    entries = [read_entry(p.parent, reg, REPO_ROOT) for p in sorted(papers_root.rglob("paper.yaml"))]
    rows, years, left_out = _claims_map_rows_and_years(entries, [])
    cm = claims_map(rows, years, left_out, reg)
    assert cm["counts"]["edge"] == 0

    pp = postprocess_claims_map(cm, reg=reg, repo_root=REPO_ROOT)

    # CXCL8 in L1: cross_modality_consistent=True, never edge
    cxcl8 = [b for b in pp["layers"]["L1"]["links"] if b["target"] == f"gene:{CXCL8_HS}"]
    assert len(cxcl8) == 1
    assert cxcl8[0]["cross_modality_consistent"] is True
    assert cxcl8[0]["has_strict_edge"] is False
    assert cxcl8[0]["status"] != "edge"
    assert cxcl8[0]["bundle_status"] == "gene_unified_same_ctx"

    # TSC2 in L2 (orthologs OFF): 2-paper cross-context bundle with explicit context_diff, never edge
    tsc2_l2 = [
        b
        for b in pp["layers"]["L2"]["links"]
        if b["source"] == f"perturbation:mutation gene:{TSC2_HS}" and b["target"] == f"gene:{TSC2_HS}"
    ]
    assert len(tsc2_l2) == 1
    assert tsc2_l2[0]["n_papers"] == 2
    assert tsc2_l2[0]["context_agreement"] == "context_divergent"
    assert tsc2_l2[0]["has_strict_edge"] is False
    assert tsc2_l2[0]["bundle_status"] == "related_across_contexts"
    assert "cell_line" in tsc2_l2[0]["context_diff"]["differing_fields"]
    assert "SCC131" in json.dumps(tsc2_l2[0]["context_diff"])
    assert "3H9-1B1" in json.dumps(tsc2_l2[0]["context_diff"])

    # Ruling #3: Tsc2 (1:1) bridges to TSC2 in L2_ortholog, while Gzmb (1:n) stays separate
    orth_map = pp["orthologs_1to1"]
    assert orth_map[TSC2_MM]["human_id"] == TSC2_HS
    assert GZMB_MM not in orth_map
    l2_orth_nodes = {n["id"] for n in pp["layers"]["L2_ortholog"]["nodes"]}
    assert f"gene:{TSC2_MM}" not in l2_orth_nodes
    assert f"gene:{GZMB_MM}" in l2_orth_nodes
    tsc2_orth = [
        b
        for b in pp["layers"]["L2_ortholog"]["links"]
        if b["source"] == f"perturbation:mutation gene:{TSC2_HS}" and b["target"] == f"gene:{TSC2_HS}"
    ]
    assert len(tsc2_orth) == 1
    assert tsc2_orth[0]["n_papers"] == 3  # PMC4041451 + PMC7303179 + PMC8880001
    assert tsc2_orth[0]["has_strict_edge"] is False


# ---------------------------------------------------------------- 4. Immutability, SQLite, no-quotes, API, and UI


def test_immutability_sqlite_no_quotes_api_and_ui_layer_switching(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    quote_sentinel = "RESTRICTED_NO_REUSE_SENTINEL_QUOTE_KAN237_DO_NOT_LEAK"
    anchor_sentinel = "RESTRICTED_ANCHOR_SENTINEL_KAN237"

    p1 = _write_v04_paper(
        papers_root,
        "PMC9910001",
        access_status="free_to_read_no_reuse",
        license_str="all-rights-reserved",
        contexts=[
            {
                "context_id": "c1",
                "taxon": HUMAN,
                "anatomy": [],
                "cell_type": [],
                "cell_line": {"kind": "cell_line", "label": "MCF7"},
                "model_system": "human_cell_line",
                "sex": "not_reported",
                "age_or_stage": "not_reported",
            }
        ],
        experiments=[
            {
                "experiment_id": "e1",
                "locator": "Figure 1",
                "assay": "UNRESOLVED:RT-qPCR",
                "design": "controlled_laboratory_experiment",
                "context_id": "c1",
                "reported_n": "3",
                "reported_unit": "independent_culture",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }
        ],
        claims=[
            {
                "claim_id": "c01",
                "subject": {"kind": "rna", "label": "SYNTH_GENE_A", "id": SYNTH_GENE_A},
                "predicate": "differs_between",
                "object": {"kind": "disease", "label": "synthetic condition A", "id": SYNTH_DISEASE},
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "vehicle"}},
                "context_id": "c1",
                "significance": "significant",
                "claim_type": "qualitative_result",
                "asserted_strength": "associational",
                "author_certainty": "demonstrated",
                "backed_by": ["e1"],
                "rests_on": "text",
                "locator": {"section": "Results", "quote": quote_sentinel, "short_anchor": anchor_sentinel},
            }
        ],
    )
    p2 = _write_v04_paper(
        papers_root,
        "PMC9910002",
        contexts=[
            {
                "context_id": "c1",
                "taxon": HUMAN,
                "anatomy": [],
                "cell_type": [],
                "cell_line": {"kind": "cell_line", "label": "HeLa"},
                "model_system": "human_cell_line",
                "sex": "not_reported",
                "age_or_stage": "not_reported",
            }
        ],
        experiments=[
            {
                "experiment_id": "e1",
                "locator": "Figure 2",
                "assay": "UNRESOLVED:RT-qPCR",
                "design": "controlled_laboratory_experiment",
                "context_id": "c1",
                "reported_n": "3",
                "reported_unit": "independent_culture",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }
        ],
        claims=[
            {
                "claim_id": "c01",
                "subject": {"kind": "protein", "label": "SYNTH_GENE_A", "id": SYNTH_GENE_A},
                "predicate": "differs_between",
                "object": {"kind": "disease", "label": "synthetic condition A", "id": SYNTH_DISEASE},
                "direction": "decrease",
                "comparison": {"type": "two_group", "comparator": {"label": "control"}},
                "context_id": "c1",
                "significance": "significant",
                "claim_type": "qualitative_result",
                "asserted_strength": "associational",
                "author_certainty": "demonstrated",
                "backed_by": ["e1"],
                "rests_on": "text",
                "locator": {"section": "Results", "quote": "Open access quote."},
            },
            {
                "claim_id": "c02",
                "subject": {"kind": "gene", "label": "SYNTH_GENE_B", "id": SYNTH_GENE_B},
                "predicate": "differs_between",
                "object": {"kind": "measured_outcome", "label": "cell proliferation"},
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "control"}},
                "context_id": "c1",
                "significance": "significant",
                "claim_type": "qualitative_result",
                "asserted_strength": "associational",
                "author_certainty": "demonstrated",
                "backed_by": ["e1"],
                "rests_on": "text",
                "locator": {"section": "Results", "quote": "Open access quote 2."},
            },
            {
                "claim_id": "c03",
                "subject": {"kind": "gene", "label": "SYNTH_GENE_B", "id": SYNTH_GENE_B},
                "predicate": "positively_associated_with",
                "object": {"kind": "pathway_or_process", "label": "cell proliferation"},
                "direction": "increase",
                "comparison": {"type": "continuous"},
                "context_id": "c1",
                "significance": "significant",
                "claim_type": "qualitative_result",
                "asserted_strength": "associational",
                "author_certainty": "demonstrated",
                "backed_by": ["e1"],
                "rests_on": "text",
                "locator": {"section": "Results", "quote": "Open access quote 3."},
            },
        ],
    )
    yaml_digests_before = {
        str(p): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(papers_root.rglob("claims.yaml"))
    }

    exp_dir = tmp_path / "export"
    rel_dir = tmp_path / "release"
    export_site_data([SYNTH_DISEASE], papers_root, views, exp_dir, reg=reg, release_dir=rel_dir)

    # Canonical claims.yaml and claims_map.json immutability
    yaml_digests_after = {
        str(p): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(papers_root.rglob("claims.yaml"))
    }
    assert yaml_digests_before == yaml_digests_after

    cm_doc = json.loads((exp_dir / "claims_map.json").read_text(encoding="utf-8"))
    cm_before = copy.deepcopy(cm_doc)
    entries = [read_entry(p1, reg, REPO_ROOT), read_entry(p2, reg, REPO_ROOT)]
    rows_direct, yrs_direct, lo_direct = _claims_map_rows_and_years(entries, [])
    cm_direct = claims_map(rows_direct, yrs_direct, lo_direct, reg)
    assert cm_doc["counts"] == cm_direct["counts"]
    assert cm_doc["links"] == cm_direct["links"]
    assert cm_doc["nodes"] == cm_direct["nodes"]
    assert cm_doc == cm_before

    # SQLite schema v0.3, 5 additive tables, count conservation, and zero quote leakage
    db_path = rel_dir / MAP_SQLITE_FILENAME
    assert MAP_SQLITE_SCHEMA_VERSION == "0.3"
    assert quote_sentinel.encode("utf-8") not in db_path.read_bytes()
    assert anchor_sentinel.encode("utf-8") not in db_path.read_bytes()

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        validate_map_sqlite_no_quotes(conn)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {
            "node_clusters",
            "node_cluster_members",
            "link_bundles",
            "link_bundle_members",
            "unresolved_term_candidates",
        } <= tables

        # Every strict link belongs to at least one bundle in L1 and L2
        strict_keys = {r[0] for r in conn.execute("SELECT link_key FROM links")}
        for layer in ("L1", "L2", "L3"):
            covered = {
                r[0]
                for r in conn.execute(
                    "SELECT bm.link_key FROM link_bundle_members bm "
                    "JOIN link_bundles lb ON lb.bundle_id = bm.bundle_id WHERE lb.layer = ?",
                    (layer,),
                )
            }
            assert covered == strict_keys

        # Ranked unresolved_term_candidates includes RT-qPCR from open_access_reuse PMC9910002 (excluding no-reuse PMC9910001)
        uc_rows = conn.execute(
            "SELECT kind, canonical_label, paper_count, occurrence_count "
            "FROM unresolved_term_candidates ORDER BY paper_count DESC, occurrence_count DESC"
        ).fetchall()
        assert uc_rows
        assert ("assay", "rt qpcr", 1, 1) in uc_rows
    finally:
        conn.close()

    # Build static site & test layered JSON payloads + default Gene-unified (L1) HTML
    site_dir = tmp_path / "dist"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, papers_root=papers_root)

    map_html = (site_dir / "map" / "index.html").read_text(encoding="utf-8")
    assert 'data-map-network data-graph-src="graph.json"' in map_html
    assert 'data-graph-gene-src="graph_gene.json"' in map_html
    assert 'data-graph-bundles-src="graph_bundles.json"' in map_html
    assert 'data-map-default-layer="gene"' in map_html
    assert 'data-map-layer="gene" aria-pressed="true"' in map_html
    assert 'data-map-layer="strict" aria-pressed="false"' in map_html
    assert 'data-map-layer="bundle" aria-pressed="false"' in map_html
    assert 'data-map-orthologs' in map_html

    for gname in ("graph.json", "graph_gene.json", "graph_bundles.json", "graph_bundles_orthologs.json"):
        gpath = site_dir / "map" / gname
        assert gpath.is_file()
        raw_text = gpath.read_text(encoding="utf-8")
        assert quote_sentinel not in raw_text
        map_network.validate_map_network_payload(json.loads(raw_text))

    layers_path = site_dir / "map" / "map_layers.json"
    assert layers_path.is_file()
    layers_text = layers_path.read_text(encoding="utf-8")
    assert quote_sentinel not in layers_text
    layers_doc = json.loads(layers_text)
    assert len(layers_doc["concept_groups"]) == 1

    # Lab Server API: /api/links?view=strict|gene|bundle + /api/unresolved
    bundle_dir = tmp_path / "bundle"
    shutil.copytree(site_dir, bundle_dir / "site")
    (bundle_dir / "map").mkdir()
    shutil.copy2(db_path, bundle_dir / "map" / MAP_SQLITE_FILENAME)
    client = TestClient(create_app(bundle_dir, enable_api=True))

    r_strict = client.get(f"/api/links?node={SYNTH_GENE_A}")
    assert r_strict.status_code == 200
    assert r_strict.json()["total"] == 2
    assert_no_quote_fields(r_strict.json())

    r_gene = client.get(f"/api/links?node={SYNTH_GENE_A}&view=gene")
    assert r_gene.status_code == 200
    d_gene = r_gene.json()
    assert d_gene["view"] == "gene"
    assert d_gene["total"] == 2  # different cell lines (MCF7 vs HeLa) stay separate in L1
    assert d_gene["links"][0]["bundle"]["layer"] == "L1"
    assert_no_quote_fields(d_gene)

    r_bundle = client.get(f"/api/links?node={SYNTH_GENE_A}&view=bundle")
    assert r_bundle.status_code == 200
    d_bundle = r_bundle.json()
    assert d_bundle["view"] == "bundle"
    assert d_bundle["total"] == 1  # collapsed across MCF7 & HeLa in L2
    b_info = d_bundle["links"][0]["bundle"]
    assert b_info["layer"] == "L2"
    assert b_info["status"] == "related_across_contexts"
    assert b_info["has_strict_edge"] is False
    assert b_info["strict_link_count"] == 2
    assert b_info["context_agreement"] == "context_divergent"
    assert b_info["modality_discordant"] is True
    assert len(b_info["member_links"]) == 2
    assert "cell_line" in b_info["context_diff"]["differing_fields"]
    assert quote_sentinel not in r_bundle.text
    assert_no_quote_fields(d_bundle)

    # Concept group surfaced on /api/links for cell proliferation
    r_cg = client.get(f"/api/links?node={SYNTH_GENE_B}&view=bundle")
    assert r_cg.status_code == 200
    assert len(r_cg.json()["concept_groups"]) == 1

    # Validation errors on bad view / orthologs
    assert client.get(f"/api/links?node={SYNTH_GENE_A}&view=invalid").status_code == 400
    assert client.get(f"/api/links?node={SYNTH_GENE_A}&orthologs=maybe").status_code == 400

    # /api/unresolved
    r_unres = client.get("/api/unresolved")
    assert r_unres.status_code == 200
    assert r_unres.json()["total"] >= 1
    assert quote_sentinel not in r_unres.text
    assert_no_quote_fields(r_unres.json())

    # JS DOM safety & layer switching check in Node VM
    node_bin = _find_node_binary()
    if node_bin is None:
        pytest.skip("Node.js binary not installed on this runner")
    js_path = REPO_ROOT / "web" / "assets" / "map_network.js"
    subprocess.run([str(node_bin), "--check", str(js_path)], check=True)

    g_strict = json.loads((site_dir / "map" / "graph.json").read_text(encoding="utf-8"))
    g_gene = json.loads((site_dir / "map" / "graph_gene.json").read_text(encoding="utf-8"))
    g_bundle = json.loads((site_dir / "map" / "graph_bundles.json").read_text(encoding="utf-8"))
    g_orth = json.loads((site_dir / "map" / "graph_bundles_orthologs.json").read_text(encoding="utf-8"))

    harness = r"""
const fs = require('fs');
const vm = require('vm');
const jsPath = process.argv[2];
const data = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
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
    this.checked = false;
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
  setAttribute(k, v) { if (this !== stage && !allowedAttrs.has(k)) attrViolations.push(k); this.attrs[k] = String(v); }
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
stage.setAttribute('data-graph-bundles-src', 'graph_bundles.json');
stage.setAttribute('data-graph-orthologs-src', 'graph_bundles_orthologs.json');
stage.setAttribute('data-map-layers-src', 'map_layers.json');
stage.setAttribute('data-map-default-layer', 'gene');
const staticFallback = new El('div'); staticFallback.setAttribute('data-map-static-fallback', '');
const statusEl = new El('div'); statusEl.setAttribute('data-map-status', '');
const inspector = new El('aside'); inspector.setAttribute('data-map-inspector', '');
const canvas = new El('canvas'); canvas.setAttribute('data-map-canvas', '');
const btnL0 = new El('button'); btnL0.setAttribute('data-map-layer', 'strict');
const btnL1 = new El('button'); btnL1.setAttribute('data-map-layer', 'gene');
const btnL2 = new El('button'); btnL2.setAttribute('data-map-layer', 'bundle');
const chkOrth = new El('input'); chkOrth.setAttribute('data-map-orthologs', '');
[staticFallback, statusEl, inspector, canvas, btnL0, btnL1, btnL2, chkOrth].forEach(c => stage.appendChild(c));
attrViolations.length = 0;

const fetchedUrls = [];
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
    fetchedUrls.push(String(url));
    const map = {
      'graph.json': data.strict,
      'graph_gene.json': data.gene,
      'graph_bundles.json': data.bundle,
      'graph_bundles_orthologs.json': data.orth,
      'map_layers.json': data.layers
    };
    if (map[url]) return Promise.resolve({ ok: true, json: () => Promise.resolve(map[url]) });
    return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({}) });
  },
  Math, Number, String, Array, Object, Promise, Date
};
vm.runInNewContext(code, sandbox);
async function settle() { for (let i = 0; i < 8; i++) await new Promise(r => setImmediate(r)); }
setImmediate(async () => {
  await settle();
  const l1Status = statusEl.textContent;
  const l1Pressed = btnL1.getAttribute('aria-pressed');
  btnL2.click();
  await settle();
  const l2Status = statusEl.textContent;
  const hubBtn = inspector.querySelector('[data-map-hub-btn="0"]');
  if (hubBtn) hubBtn.click();
  await settle();
  const l2Inspector = inspector.textContent;
  chkOrth.checked = true;
  (chkOrth.listeners.change || []).forEach(fn => fn());
  await settle();
  const orthChecked = chkOrth.checked;
  btnL0.click();
  await settle();
  const l0Status = statusEl.textContent;
  process.stdout.write(JSON.stringify({ fetchedUrls, l1Status, l1Pressed, l2Status, l2Inspector, orthChecked, l0Status, attrViolations }));
});
"""
    bundle_json_path = tmp_path / "vm_data.json"
    bundle_json_path.write_text(
        json.dumps(
            {
                "strict": g_strict,
                "gene": g_gene,
                "bundle": g_bundle,
                "orth": g_orth,
                "layers": layers_doc,
            }
        ),
        encoding="utf-8",
    )
    hpath = tmp_path / "vm_harness.js"
    hpath.write_text(harness, encoding="utf-8")
    proc = subprocess.run(
        [str(node_bin), str(hpath), str(js_path), str(bundle_json_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(proc.stdout)
    assert res["attrViolations"] == []
    assert res["l1Pressed"] == "true"
    assert "graph_gene.json" in res["fetchedUrls"]
    assert "graph_bundles.json" in res["fetchedUrls"]
    assert "graph_bundles_orthologs.json" in res["fetchedUrls"]
    assert "graph.json" in res["fetchedUrls"]
    assert "Context-divergent" in res["l2Inspector"] or "mRNA != protein" in res["l2Inspector"]
    assert "Shared:" in res["l2Inspector"]
    assert res["orthChecked"] is True


def test_js_concept_group_jump_and_api_concept_groups(tmp_path: Path) -> None:
    node_bin = _find_node_binary()
    if node_bin is None:
        pytest.skip("Node.js binary not installed on this runner")
    js_path = REPO_ROOT / "web" / "assets" / "map_network.js"

    # Deliberately place measured_outcome at idx 0 before pathway_or_process (UI kind 'other') at idx 1,
    # and include a strict-mode /api/links response with concept_groups (no map_layers node_meta for strict).
    graph_payload = {
        "v": 1,
        "meta": {
            "total_nodes": 3,
            "total_links": 2,
            "shown_nodes": 3,
            "shown_links": 2,
            "components": 1,
            "multi_paper_nodes": 1,
            "edges_2plus": 0,
            "truncated": False,
        },
        "nodes": [
            [0, "cell proliferation", "measured_outcome", "", 0, 2, 3, 1, 0, 0.0, 0.0, ""],
            [1, "cell proliferation", "other", "", 0, 1, 1, 1, 0, 25.0, 0.0, ""],
            [2, "TP53", "gene", "ENSG00000141510", 1, 2, 4, 2, 0, -25.0, 0.0, "gene:ENSG00000141510"],
        ],
        "links": [
            [2, 0, 0, 1, 0, 1, 1, 1, "increases", "papers", ["PMC9910002"]],
            [2, 1, 0, 0, 0, 1, 1, 1, "associated", "papers", ["PMC9910002"]],
        ],
        "papers": [["PMC9910002", [0, 1, 2]]],
    }
    layers_payload = {
        "v": 1,
        "summary": {},
        "node_meta": {
            "gene": {
                "0": {"cg": "concept_group:cell proliferation"},
                "1": {"cg": "concept_group:cell proliferation"},
            },
            "bundle": {},
            "bundle_ortholog": {},
        },
        "link_meta": {"gene": {}, "bundle": {}, "bundle_ortholog": {}},
        "concept_groups": [
            {
                "id": "concept_group:cell proliferation",
                "label": "cell proliferation",
                "members": [
                    {"id": "measured_outcome:cell proliferation", "kind": "measured_outcome", "label": "cell proliferation", "np": 2, "nc": 3},
                    {"id": "pathway_or_process:cell proliferation", "kind": "pathway_or_process", "label": "cell proliferation", "np": 1, "nc": 1},
                ],
            }
        ],
    }

    harness = r"""
const fs = require('fs');
const vm = require('vm');
const jsPath = process.argv[2];
const data = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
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
    this.checked = false;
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
  setAttribute(k, v) { if (this !== stage && !allowedAttrs.has(k)) attrViolations.push(k); this.attrs[k] = String(v); }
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
        } else if (sel === 'button.map-conn-jump' && ch.tagName === 'BUTTON' && ch.className === 'map-conn-jump') {
          out.push(ch);
        } else if (sel === 'div.map-conn-card' && ch.tagName === 'DIV' && String(ch.className || '').split(/\s+/).includes('map-conn-card')) {
          out.push(ch);
        } else if (sel === 'div.map-concept-groups button.map-conn-jump') {
          // handled below via subtree
        }
        walk(ch);
      }
    };
    if (sel === 'div.map-concept-groups button.map-conn-jump') {
      const boxes = [];
      const findBoxes = (n) => {
        for (const ch of n.children) {
          if (ch.tagName === 'DIV' && ch.className === 'map-concept-groups') boxes.push(ch);
          findBoxes(ch);
        }
      };
      findBoxes(this);
      boxes.forEach(b => out.push(...b.querySelectorAll('button.map-conn-jump')));
      return out;
    }
    walk(this);
    return out;
  }
}
const stage = new El('div');
stage.setAttribute('data-map-network', '');
stage.setAttribute('data-graph-src', 'graph.json');
stage.setAttribute('data-graph-gene-src', 'graph_gene.json');
stage.setAttribute('data-graph-bundles-src', 'graph_bundles.json');
stage.setAttribute('data-map-layers-src', 'map_layers.json');
stage.setAttribute('data-map-default-layer', 'gene');
const staticFallback = new El('div'); staticFallback.setAttribute('data-map-static-fallback', '');
const statusEl = new El('div'); statusEl.setAttribute('data-map-status', '');
const inspector = new El('aside'); inspector.setAttribute('data-map-inspector', '');
const canvas = new El('canvas'); canvas.setAttribute('data-map-canvas', '');
const btnL0 = new El('button'); btnL0.setAttribute('data-map-layer', 'strict');
const btnL1 = new El('button'); btnL1.setAttribute('data-map-layer', 'gene');
const btnL2 = new El('button'); btnL2.setAttribute('data-map-layer', 'bundle');
[staticFallback, statusEl, inspector, canvas, btnL0, btnL1, btnL2].forEach(c => stage.appendChild(c));
attrViolations.length = 0;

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
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true, status: 'ok', api_version: '1', build_commit: 'aaaaaaa' }) });
    }
    if (s === 'graph.json' || s === 'graph_gene.json' || s === 'graph_bundles.json') {
      return Promise.resolve({ ok: true, json: () => Promise.resolve(data.graph) });
    }
    if (s === 'map_layers.json') {
      return Promise.resolve({ ok: true, json: () => Promise.resolve(data.layers) });
    }
    if (s.startsWith('/api/links?')) {
      if (s.includes('view=bundle')) {
        const diffRows12 = Array.from({ length: 12 }, (_, i) => ({
          paper_ids: ['PMC' + i], modality: 'gene', form: 'total', directions: ['increase'], differing: { cell_line: 'L' + i }
        }));
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({
            api_version: '1',
            total: 2,
            has_more: false,
            links: [
              {
                source_id: 'gene:ENSG00000141510', s: 'TP53', sk: 'ENSG00000141510', t: 'cell proliferation', tk: '',
                p: 'differs between', dir: true, st: 'claim', d: '', da: false, np: 3, nc: 3, pids: ['PMC1', 'PMC2', 'PMC3'],
                bundle: {
                  has_strict_edge: true, strict_edge_papers: 2, strict_link_count: 17,
                  context_agreement: 'context_divergent',
                  context_diff: { shared: { taxon: 'Human' }, differing_fields: ['cell_line'], rows: diffRows12, rows_total: 17 }
                }
              },
              {
                source_id: 'gene:ENSG00000141510', s: 'TP53', sk: 'ENSG00000141510', t: 'other pathway', tk: '',
                p: 'increases', dir: true, st: 'edge', d: 'increase', da: true, np: 2, nc: 2, pids: ['PMC4', 'PMC5'],
                bundle: { has_strict_edge: true, strict_edge_papers: 2, strict_link_count: 1, context_agreement: 'consistent_across_contexts' }
              }
            ],
            concept_groups: []
          })
        });
      }
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({
          api_version: '1',
          total: 1,
          has_more: false,
          links: [
            { source_id: 'gene:ENSG00000141510', s: 'TP53', sk: 'ENSG00000141510', t: 'cell proliferation', tk: '', p: 'increases', dir: true, st: 'claim', d: 'increase', da: true, np: 1, nc: 1, pids: ['PMC9910002'] }
          ],
          concept_groups: [
            {
              group_id: 'concept_group:cell proliferation',
              canonical_label: 'cell proliferation',
              members: [
                { node_id: 'measured_outcome:cell proliferation', member_role: 'measured_outcome', kind: 'measured_outcome', label: 'cell proliferation' },
                { node_id: 'pathway_or_process:cell proliferation', member_role: 'pathway_or_process', kind: 'other', label: 'cell proliferation' }
              ]
            }
          ]
        })
      });
    }
    return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({}) });
  },
  Math, Number, String, Array, Object, Promise, Date
};
vm.runInNewContext(code, sandbox);
async function settle() { for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r)); }
setImmediate(async () => {
  await settle();
  // 1. In L1, select measured_outcome (idx 0) -> must expose jump button to pathway_or_process (idx 1, kind 'other')
  const hubOutcome = inspector.querySelector('[data-map-hub-btn="0"]');
  hubOutcome.click();
  await settle();
  const outcomeJumpTexts = inspector.querySelectorAll('div.map-concept-groups button.map-conn-jump').map(b => b.textContent);

  // 2. Click that jump button -> must select pathway_or_process (idx 1) and expose jump button back to measured_outcome
  const jumpBtn = inspector.querySelectorAll('div.map-concept-groups button.map-conn-jump')[0];
  jumpBtn.click();
  await settle();
  const afterJumpInspector = inspector.textContent;
  const pathwayJumpTexts = inspector.querySelectorAll('div.map-concept-groups button.map-conn-jump').map(b => b.textContent);

  // 3. Switch to Strict (L0), where node_meta has no strict entry, select TP53 (idx 2) -> /api/links concept_groups must render!
  btnL0.click();
  await settle();
  const hubTp53 = inspector.querySelector('[data-map-hub-btn="2"]');
  hubTp53.click();
  await settle();
  const strictApiInspector = inspector.textContent;
  const strictApiJumpTexts = inspector.querySelectorAll('div.map-concept-groups button.map-conn-jump').map(b => b.textContent);

  // 4. Switch to Cross-context (L2), select TP53 -> verify Includes L0 edge (2p), Edge (2p), and + 5 more strict links
  btnL2.click();
  await settle();
  const hubTp53L2 = inspector.querySelector('[data-map-hub-btn="2"]');
  hubTp53L2.click();
  await settle();
  const bundleCards = inspector.querySelectorAll('div.map-conn-card').map(c => c.textContent);

  process.stdout.write(JSON.stringify({
    outcomeJumpTexts,
    afterJumpInspector,
    pathwayJumpTexts,
    strictApiInspector,
    strictApiJumpTexts,
    bundleCards,
    attrViolations
  }));
});
"""
    bundle_path = tmp_path / "cg_vm_data.json"
    bundle_path.write_text(json.dumps({"graph": graph_payload, "layers": layers_payload}), encoding="utf-8")
    hpath = tmp_path / "cg_vm_harness.js"
    hpath.write_text(harness, encoding="utf-8")
    proc = subprocess.run(
        [str(node_bin), str(hpath), str(js_path), str(bundle_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(proc.stdout)
    assert res["attrViolations"] == []
    assert res["outcomeJumpTexts"] == ["pathway or process"]
    assert "Other" in res["afterJumpInspector"]
    assert res["pathwayJumpTexts"] == ["measured outcome"]
    assert "Concept group (cell proliferation):" in res["strictApiInspector"]
    assert res["strictApiJumpTexts"] == ["measured outcome", "pathway or process"]
    multi_card = next(c for c in res["bundleCards"] if "differs between" in c)
    single_card = next(c for c in res["bundleCards"] if "increases" in c)
    assert "Includes L0 edge (2p)" in multi_card
    assert "Edge (3p)" not in multi_card
    assert "+ 5 more strict links" in multi_card
    assert "Edge (2p)" in single_card
    assert "Includes L0 edge" not in single_card


def test_b2_hyphen_folding_preserves_markers_and_genotypes() -> None:
    assert canonicalize_surface_label("CD4- T cell count") != canonicalize_surface_label("CD4 T cell count")
    assert canonicalize_surface_label("CD4- T cell count") == "cd4- t cell count"
    assert canonicalize_surface_label("CD8+ T cell count") != canonicalize_surface_label("CD8- T cell count")
    assert canonicalize_surface_label("Tsc2-/- mouse survival") != canonicalize_surface_label("Tsc2 mouse survival")
    assert canonicalize_surface_label("Tsc2-/- mouse survival") == "tsc2-/- mouse survival"
    assert canonicalize_surface_label("Tsc2+/- mouse survival") != canonicalize_surface_label("Tsc2+/+ mouse survival")
    assert canonicalize_surface_label("ER- tumor growth") != canonicalize_surface_label("ER tumor growth")
    assert canonicalize_surface_label("c.-14G>A variant") == "c.-14g>a variant"
    assert canonicalize_surface_label("TNF-α level") == "tnf alpha level"
    assert canonicalize_surface_label("S-phase fraction") == "s phase fraction"
    assert canonicalize_surface_label("S–phase fraction") == "s phase fraction"
    assert canonicalize_surface_label("IL—6 level") == "il 6 level"
    assert canonicalize_surface_label("G2/M arrest") == "g2 m arrest"
    # N2: compound markers with sign hyphen directly before next marker stay apart
    assert canonicalize_surface_label("CD4-CD8+ T cell count") != canonicalize_surface_label("CD4 CD8+ T cell count")
    assert canonicalize_surface_label("CD4-CD8- T cell count") != canonicalize_surface_label("CD4 CD8- T cell count")
    assert canonicalize_surface_label("CD3-CD56+ cell count") != canonicalize_surface_label("CD3 CD56+ cell count")
    assert canonicalize_surface_label("CD4-CD8+CD3+ cell count") != canonicalize_surface_label("CD4 CD8+CD3+ cell count")


def _make_strict_link(
    *,
    source: str,
    target: str,
    family: str,
    paper_id: str,
    claim_id: str,
    direction: str,
    status: str = "claim",
    ctx: dict[str, Any] | None = None,
    conds: list[str] | None = None,
) -> dict[str, Any]:
    cond_list = conds or []
    key = json.dumps([family, [{"node": source}], [{"node": target}], None, None, cond_list], separators=(",", ":"))
    pred_lbl = family.replace("_", " ")
    dir_lbl = {"increase": "increases", "decrease": "decreases", "null": "no effect"}.get(direction, direction)
    return {
        "key": key,
        "source": source,
        "target": target,
        "directed": family != "associated_with",
        "predicate_family": family,
        "predicate_family_label": pred_lbl,
        "context": ctx or {},
        "n_claims": 1,
        "n_papers": 1,
        "directions": [direction],
        "directions_agree": True,
        "independence_rule": "different_paper_ids",
        "status": status,
        "papers": [
            {
                "paper_id": paper_id,
                "year": 2025,
                "dataset_ids": None,
                "claims": [
                    {
                        "claim_id": claim_id,
                        "claim_type": "finding",
                        "predicate": family,
                        "predicate_label": pred_lbl,
                        "direction": direction,
                        "direction_label": dir_lbl,
                        "significance": "significant" if direction != "null" else "not_significant",
                        "significance_label": "significant" if direction != "null" else "not significant",
                    }
                ],
            }
        ],
    }


def test_alias_validator_rejects_synonym_to_canon_and_ed1_synonyms() -> None:
    with pytest.raises(ValueError, match="canonical of another entry"):
        validate_map_aliases_doc(
            {
                "schema_version": "0.1",
                "aliases": [
                    {"canonical": "alpha measure", "kind": "measured_outcome", "synonyms": ["beta measure"]},
                    {"canonical": "beta measure", "kind": "measured_outcome", "synonyms": ["gamma measure"]},
                ],
            }
        )
    with pytest.raises(ValueError, match="edit-distance 1"):
        validate_map_aliases_doc(
            {
                "schema_version": "0.1",
                "aliases": [
                    {"canonical": "alpha liver marker", "kind": "measured_outcome", "synonyms": ["serum alt level"]},
                    {"canonical": "beta liver marker", "kind": "measured_outcome", "synonyms": ["serum ast level"]},
                ],
            }
        )


def test_b1_alias_join_uses_canonical_key_label(reg: Registry) -> None:
    gene_node = {
        "id": f"gene:{SYNTH_GENE_A}",
        "kind": "gene",
        "kind_label": "gene",
        "key": SYNTH_GENE_A,
        "label": "SYNTH_A",
        "has_registry_id": True,
        "n_claims": 2,
        "n_papers": 2,
    }
    mda_syn = {
        "id": "measured_outcome:mda content",
        "kind": "measured_outcome",
        "kind_label": "measured outcome",
        "key": "mda content",
        "label": "MDA content",
        "has_registry_id": False,
        "n_claims": 1,
        "n_papers": 1,
    }
    mda_canon = {
        "id": "measured_outcome:malondialdehyde content",
        "kind": "measured_outcome",
        "kind_label": "measured outcome",
        "key": "malondialdehyde content",
        "label": "Malondialdehyde content",
        "has_registry_id": False,
        "n_claims": 1,
        "n_papers": 1,
    }
    surv_node = {
        "id": "measured_outcome:cell survival",
        "kind": "measured_outcome",
        "kind_label": "measured outcome",
        "key": "cell survival",
        "label": "cell survival",
        "has_registry_id": False,
        "n_claims": 1,
        "n_papers": 1,
    }
    viab_node = {
        "id": "measured_outcome:cell viability",
        "kind": "measured_outcome",
        "kind_label": "measured outcome",
        "key": "cell viability",
        "label": "cell viability",
        "has_registry_id": False,
        "n_claims": 1,
        "n_papers": 1,
    }
    for ordered_pair in ([mda_syn, mda_canon], [mda_canon, mda_syn]):
        cm_fake = {
            "schema_version": "0.1",
            "counts": {"claims": 4, "nodes": 5, "links": 2, "edge": 0, "claim": 2, "left_out": 0},
            "nodes": [gene_node, *ordered_pair, surv_node, viab_node],
            "links": [
                _make_strict_link(
                    source=f"gene:{SYNTH_GENE_A}",
                    target="measured_outcome:mda content",
                    family="increases",
                    paper_id="PMC1",
                    claim_id="c1",
                    direction="increase",
                    ctx={"taxon": HUMAN},
                ),
                _make_strict_link(
                    source=f"gene:{SYNTH_GENE_A}",
                    target="measured_outcome:malondialdehyde content",
                    family="increases",
                    paper_id="PMC2",
                    claim_id="c2",
                    direction="increase",
                    ctx={"taxon": MOUSE},
                ),
            ],
        }
        pp = postprocess_claims_map(cm_fake, reg=reg, repo_root=REPO_ROOT)
        l2_nodes = {n["id"]: n for n in pp["layers"]["L2"]["nodes"]}
        mda_l2 = l2_nodes["measured_outcome:malondialdehyde content"]
        assert mda_l2["label"] == "malondialdehyde content"
        assert mda_l2["member_count"] == 2
        assert "measured_outcome:cell survival" in l2_nodes
        assert "measured_outcome:cell viability" in l2_nodes


def test_b3_and_f3_and_f1_strict_edge_bundle_l3_oq_and_api_cap(
    reg: Registry,
    tmp_path: Path,
) -> None:
    edge_lk = _make_strict_link(
        source=f"gene:{SYNTH_GENE_A}",
        target=f"disease:{SYNTH_DISEASE}",
        family="differs_between",
        paper_id="PMC1",
        claim_id="c1",
        direction="increase",
        status="edge",
        ctx={"taxon": HUMAN, "cell_line": "A549"},
    )
    edge_lk["n_papers"] = 2
    edge_lk["n_claims"] = 2
    edge_lk["papers"].append(
        {
            "paper_id": "PMC2",
            "year": 2024,
            "dataset_ids": None,
            "claims": [
                {
                    "claim_id": "c2",
                    "claim_type": "finding",
                    "predicate": "differs_between",
                    "predicate_label": "differs between",
                    "direction": "increase",
                    "direction_label": "increases",
                    "significance": "significant",
                    "significance_label": "significant",
                }
            ],
        }
    )
    disagree_claim_lk = _make_strict_link(
        source=f"protein:{SYNTH_GENE_A}",
        target=f"disease:{SYNTH_DISEASE}",
        family="differs_between",
        paper_id="PMC3",
        claim_id="c3",
        direction="decrease",
        status="claim",
        ctx={"taxon": MOUSE, "cell_line": "NIH3T3"},
    )
    oq_only_lk = _make_strict_link(
        source=f"gene:{SYNTH_GENE_A}",
        target=f"disease:{SYNTH_DISEASE}",
        family="associated_with",
        paper_id="PMC4",
        claim_id="c4",
        direction="null",
        status="claim",
        ctx={"taxon": HUMAN},
    )
    oq_only_lk["papers"][0]["claims"][0]["claim_type"] = "open_question"
    oq_only_lk["n_papers"] = 0
    oq_only_lk["n_claims"] = 0

    cm_fake = {
        "schema_version": "0.1",
        "counts": {"claims": 3, "nodes": 3, "links": 3, "edge": 1, "claim": 2, "left_out": 0},
        "nodes": [
            {"id": f"gene:{SYNTH_GENE_A}", "kind": "gene", "kind_label": "gene", "key": SYNTH_GENE_A, "label": "SYNTH_A", "has_registry_id": True, "n_claims": 2, "n_papers": 2},
            {"id": f"protein:{SYNTH_GENE_A}", "kind": "protein", "kind_label": "protein", "key": SYNTH_GENE_A, "label": "SYNTH_A", "has_registry_id": True, "n_claims": 1, "n_papers": 1},
            {"id": f"disease:{SYNTH_DISEASE}", "kind": "disease", "kind_label": "disease", "key": SYNTH_DISEASE, "label": "synthetic condition", "has_registry_id": True, "n_claims": 3, "n_papers": 3},
        ],
        "links": [edge_lk, disagree_claim_lk, oq_only_lk],
    }

    pp = postprocess_claims_map(cm_fake, reg=reg, repo_root=REPO_ROOT)
    l2_diff_bundles = [b for b in pp["layers"]["L2"]["links"] if b["predicate_family"] == "differs_between"]
    assert len(l2_diff_bundles) == 1
    b = l2_diff_bundles[0]
    assert b["n_papers"] == 3
    assert b["strict_link_count"] == 2
    assert b["has_strict_edge"] is True
    assert b["strict_edge_papers"] == 2
    assert b["status"] == "claim"
    assert b["directions_agree"] is False

    # F3: open-question-only paper (PMC4) must NOT count toward L3 paper_count
    l3_bundles = pp["layers"]["L3"]["link_bundles"]
    assert len(l3_bundles) == 1
    assert l3_bundles[0]["paper_count"] == 3

    layered = map_network.build_layered_map_network_payloads(cm_fake, reg=reg, repo_root=REPO_ROOT)
    bundle_graph_links = layered["graphs"]["bundle"]["links"]
    diff_graph_lk = next(r for r in bundle_graph_links if r[8] == "differs between")
    assert diff_graph_lk[2] == 0  # drawn as claim, NOT promoted to strict edge!
    diff_meta = next(
        m for m in layered["layers_payload"]["link_meta"]["bundle"].values()
        if m.get("se") is True and m.get("n_strict") == 2
    )
    assert diff_meta["sep"] == 2

    # Build a synthetic SQLite DB with a 15-member L2 bundle to test F1 caps + B3 API output
    extra_links = []
    extra_nodes = [
        {"id": f"gene:{SYNTH_GENE_A}", "kind": "gene", "kind_label": "gene", "key": SYNTH_GENE_A, "label": "SYNTH_A", "has_registry_id": True, "n_claims": 17, "n_papers": 17},
        {"id": f"protein:{SYNTH_GENE_A}", "kind": "protein", "kind_label": "protein", "key": SYNTH_GENE_A, "label": "SYNTH_A", "has_registry_id": True, "n_claims": 1, "n_papers": 1},
        {"id": f"disease:{SYNTH_DISEASE}", "kind": "disease", "kind_label": "disease", "key": SYNTH_DISEASE, "label": "synthetic condition", "has_registry_id": True, "n_claims": 18, "n_papers": 18},
    ]
    for k in range(15):
        lk = _make_strict_link(
            source=f"gene:{SYNTH_GENE_A}",
            target=f"disease:{SYNTH_DISEASE}",
            family="differs_between",
            paper_id=f"PMC900{k:02d}",
            claim_id=f"cx{k}",
            direction="increase",
            status="claim",
            ctx={"taxon": HUMAN, "cell_line": f"LINE_{k}"},
            conds=[f"cond{k}"],
        )
        extra_links.append(lk)
    cm_many = {
        "schema_version": "0.1",
        "counts": {"claims": 18, "nodes": 3, "links": 17, "edge": 1, "claim": 16, "left_out": 0},
        "nodes": extra_nodes,
        "links": [edge_lk, disagree_claim_lk, *extra_links],
        "left_out": [],
    }
    export_dir = tmp_path / "export_f1"
    export_dir.mkdir()
    (export_dir / "claims_map.json").write_text(json.dumps(cm_many), encoding="utf-8")
    (export_dir / "index.json").write_text(
        json.dumps(
            {
                "schema_version": "0.1",
                "build": {"share_alike": False, "layers": ["open_core"]},
                "claims_map": "claims_map.json",
                "diseases": [{"file": "d.json"}],
            }
        ),
        encoding="utf-8",
    )
    (export_dir / "d.json").write_text(
        json.dumps(
            {
                "schema_version": "0.1",
                "build": {"share_alike": False, "layers": ["open_core"]},
                "disease": {"id": SYNTH_DISEASE, "name": "synthetic condition"},
                "papers": [
                    {
                        "paper_id": pid,
                        "title": f"Paper {pid}",
                        "year": 2025,
                        "journal": "Test J",
                        "url": "https://example.org",
                        "source": "openalex",
                        "licence": "CC BY 4.0",
                        "layer": "open_core",
                        "claims_in_paper": 1,
                    }
                    for pid in ["PMC1", "PMC2", "PMC3", *[f"PMC900{k:02d}" for k in range(15)]]
                ],
            }
        ),
        encoding="utf-8",
    )
    rel_dir = tmp_path / "rel_f1"
    build_map_sqlite_release(
        export_dir,
        rel_dir,
        repo_root=REPO_ROOT,
        reg=reg,
        v02_entries=[],
        built_at="2026-12-01T00:00:00Z",
        build_commit="1234567",
    )
    db_file = rel_dir / "a4b_map.sqlite"
    api_bundle = query_node_links(db_file, node=f"gene:{SYNTH_GENE_A}", page=1, view="bundle", orthologs=False)
    b_rec = api_bundle["links"][0]
    assert b_rec["st"] == "claim"
    assert b_rec["np"] == 18
    assert b_rec["bundle"]["has_strict_edge"] is True
    assert b_rec["bundle"]["strict_edge_papers"] == 2
    assert b_rec["bundle"]["member_links_total"] == 17
    assert b_rec["bundle"]["member_links_truncated"] is True
    assert len(b_rec["bundle"]["member_links"]) == 10
    assert len(b_rec["bundle"]["context_diff"]["rows"]) == 12
    assert b_rec["bundle"]["context_diff"]["rows_total"] == 17

    # N5: static link_meta caps context_diff.rows at 12 with rows_total preserved
    layered_many = map_network.build_layered_map_network_payloads(cm_many, reg=reg, repo_root=REPO_ROOT)
    many_meta = next(
        m for m in layered_many["layers_payload"]["link_meta"]["bundle"].values()
        if m.get("n_strict") == 17
    )
    assert len(many_meta["cd"]["rows"]) == 12
    assert many_meta["cd"]["rows_total"] == 17
    assert many_meta["sep"] == 2

    # N1: unknown node AND known node with no cluster in requested layer (e.g. L2_ortholog) must return 200 empty list (never 500)
    for q_view in ("gene", "bundle"):
        for q_orth in (False, True):
            empty_res = query_node_links(db_file, node="ENSG00000999777", page=1, view=q_view, orthologs=q_orth)
            assert empty_res["links"] == []
            assert empty_res["total"] == 0
            assert empty_res["nodes"] == []

    db_no_orth = tmp_path / "rel_f1_no_orth.sqlite"
    shutil.copy2(db_file, db_no_orth)
    conn_no_orth = sqlite3.connect(db_no_orth)
    conn_no_orth.execute("DELETE FROM node_cluster_members WHERE cluster_id LIKE 'L2_ortholog:%'")
    conn_no_orth.execute("DELETE FROM node_clusters WHERE layer = 'L2_ortholog'")
    conn_no_orth.commit()
    conn_no_orth.close()
    empty_orth_res = query_node_links(db_no_orth, node=SYNTH_GENE_A, page=1, view="bundle", orthologs=True)
    assert empty_orth_res["links"] == []
    assert empty_orth_res["total"] == 0
    assert len(empty_orth_res["nodes"]) >= 1

    # N5: unbundled single-member edge keeps status='edge'; open-question-only paper on edge is excluded from strict_edge_papers
    unbundled_edge_only = copy.deepcopy(edge_lk)
    unbundled_edge_only["papers"].append(
        {
            "paper_id": "PMC99_OQ",
            "year": 2025,
            "dataset_ids": None,
            "claims": [
                {
                    "claim_id": "coq",
                    "claim_type": "open_question",
                    "predicate": "differs_between",
                    "predicate_label": "differs between",
                    "direction": "null",
                    "direction_label": "no effect",
                    "significance": "not_significant",
                    "significance_label": "not significant",
                }
            ],
        }
    )
    cm_single_edge = {
        "schema_version": "0.1",
        "counts": {"claims": 2, "nodes": 2, "links": 1, "edge": 1, "claim": 0, "left_out": 0},
        "nodes": [
            {"id": f"gene:{SYNTH_GENE_A}", "kind": "gene", "kind_label": "gene", "key": SYNTH_GENE_A, "label": "SYNTH_A", "has_registry_id": True, "n_claims": 2, "n_papers": 2},
            {"id": f"disease:{SYNTH_DISEASE}", "kind": "disease", "kind_label": "disease", "key": SYNTH_DISEASE, "label": "synthetic condition", "has_registry_id": True, "n_claims": 2, "n_papers": 2},
        ],
        "links": [unbundled_edge_only],
        "left_out": [],
    }
    pp_single = postprocess_claims_map(cm_single_edge, reg=reg, repo_root=REPO_ROOT)
    b_single = pp_single["layers"]["L2"]["links"][0]
    assert b_single["status"] == "edge"
    assert b_single["strict_edge_papers"] == 2


def test_f5_non_reuse_assay_text_excluded_from_unresolved_candidates(
    reg: Registry,
    views: Path,
    tmp_path: Path,
) -> None:
    papers_root = tmp_path / "papers_f5"
    secret_assay = "Proprietary NoReuse Assay Token"
    ctx = [
        {
            "context_id": "c1",
            "taxon": HUMAN,
            "anatomy": [],
            "cell_type": [],
            "cell_line": {"kind": "cell_line", "label": "HeLa"},
            "model_system": "human_cell_line",
            "sex": "not_reported",
            "age_or_stage": "not_reported",
        }
    ]
    p1 = _write_v04_paper(
        papers_root,
        "PMC9920001",
        access_status="free_to_read_no_reuse",
        license_str="Copyrighted Test Journal",
        contexts=ctx,
        experiments=[
            {
                "experiment_id": "e1",
                "locator": "Figure 1",
                "assay": f"UNRESOLVED:{secret_assay}",
                "design": "controlled_laboratory_experiment",
                "context_id": "c1",
                "reported_n": "3",
                "reported_unit": "independent_culture",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }
        ],
        claims=[
            {
                "claim_id": "c01",
                "subject": {"kind": "gene", "label": "SYNTH_GENE_A", "id": SYNTH_GENE_A},
                "predicate": "differs_between",
                "object": {"kind": "disease", "label": "synthetic condition A", "id": SYNTH_DISEASE},
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "vehicle"}},
                "context_id": "c1",
                "significance": "significant",
                "claim_type": "qualitative_result",
                "asserted_strength": "associational",
                "author_certainty": "demonstrated",
                "backed_by": ["e1"],
                "rests_on": "text",
                "locator": {"section": "Results", "quote": "Restricted quote text."},
            }
        ],
    )
    p2 = _write_v04_paper(
        papers_root,
        "PMC9920002",
        access_status="open_access_reuse",
        license_str="CC-BY-4.0",
        contexts=ctx,
        experiments=[
            {
                "experiment_id": "e1",
                "locator": "Figure 1",
                "assay": "UNRESOLVED:OpenAccess Assay X",
                "design": "controlled_laboratory_experiment",
                "context_id": "c1",
                "reported_n": "3",
                "reported_unit": "independent_culture",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }
        ],
        claims=[
            {
                "claim_id": "c01",
                "subject": {"kind": "gene", "label": "SYNTH_GENE_B", "id": SYNTH_GENE_B},
                "predicate": "differs_between",
                "object": {"kind": "disease", "label": "synthetic condition A", "id": SYNTH_DISEASE},
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "control"}},
                "context_id": "c1",
                "significance": "significant",
                "claim_type": "qualitative_result",
                "asserted_strength": "associational",
                "author_certainty": "demonstrated",
                "backed_by": ["e1"],
                "rests_on": "text",
                "locator": {"section": "Results", "quote": "Open quote text."},
            }
        ],
    )

    exp_dir = tmp_path / "export_f5"
    rel_dir = tmp_path / "release_f5"
    export_site_data([SYNTH_DISEASE], papers_root, views, exp_dir, reg=reg, release_dir=rel_dir)
    conn = sqlite3.connect(rel_dir / MAP_SQLITE_FILENAME)
    rows = conn.execute("SELECT kind, canonical_label, sample_label FROM unresolved_term_candidates").fetchall()
    conn.close()
    flat = json.dumps(rows)
    assert secret_assay not in flat
    assert secret_assay.lower() not in flat
    assert "OpenAccess Assay X" in flat

    # Also verify direct postprocess_claims_map call filters non-reuse AND missing access_status (N3) + papers_root plumbing (N6)
    cm_doc = json.loads((exp_dir / "claims_map.json").read_text(encoding="utf-8"))
    entries = [read_entry(p1, reg, REPO_ROOT), read_entry(p2, reg, REPO_ROOT)]
    pp_direct = postprocess_claims_map(cm_doc, reg=reg, repo_root=REPO_ROOT, v02_entries=entries, papers_root=papers_root)
    flat_direct = json.dumps(pp_direct["unresolved_candidates"])
    assert secret_assay not in flat_direct
    assert secret_assay.lower() not in flat_direct
    assert "OpenAccess Assay X" in flat_direct

    # N3: missing access_status in v02_entries MUST be excluded (fail-closed)
    missing_entries = [
        {
            "paper_id": "PMC9920099",
            "paper": {},
            "experiments": [{"assay": "UNRESOLVED:MissingStatus Assay"}],
        }
    ]
    pp_missing = postprocess_claims_map(cm_doc, reg=reg, repo_root=REPO_ROOT, v02_entries=missing_entries)
    assert "MissingStatus Assay" not in json.dumps(pp_missing["unresolved_candidates"])

    # N6: papers_root scan (v02_entries=None) enforces access_status, missing paper.yaml, allowed_paper_ids, and excluded_folders
    no_paper_dir = papers_root / "PMC9920" / "PMC9920003"
    no_paper_dir.mkdir(parents=True, exist_ok=True)
    (no_paper_dir / "experiments.yaml").write_text(
        yaml.safe_dump({"schema_version": "0.4", "paper_id": "PMC9920003", "experiments": [{"assay": "UNRESOLVED:Orphan Assay"}]}),
        encoding="utf-8",
    )
    pp_root = postprocess_claims_map(cm_doc, reg=reg, repo_root=REPO_ROOT, papers_root=papers_root)
    flat_root = json.dumps(pp_root["unresolved_candidates"])
    assert secret_assay not in flat_root
    assert "Orphan Assay" not in flat_root
    assert "OpenAccess Assay X" in flat_root

    pp_excl = postprocess_claims_map(
        cm_doc,
        reg=reg,
        repo_root=REPO_ROOT,
        papers_root=papers_root,
        excluded_folders={"PMC9920002"},
    )
    assert "OpenAccess Assay X" not in json.dumps(pp_excl["unresolved_candidates"])

    pp_disallowed = postprocess_claims_map(
        cm_doc,
        reg=reg,
        repo_root=REPO_ROOT,
        papers_root=papers_root,
        allowed_paper_ids={"PMC9920001"},
    )
    assert "OpenAccess Assay X" not in json.dumps(pp_disallowed["unresolved_candidates"])
    pp_disallowed_v02 = postprocess_claims_map(
        cm_doc,
        reg=reg,
        repo_root=REPO_ROOT,
        v02_entries=[entries[1]],
        allowed_paper_ids={"PMC9920001"},
    )
    assert "OpenAccess Assay X" not in json.dumps(pp_disallowed_v02["unresolved_candidates"])



