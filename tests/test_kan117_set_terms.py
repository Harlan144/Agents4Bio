"""KAN-117: set terms (complexes, families, processes, cellular components, cell lines), member relations,
parent relations, equivalence links, and backend compiled set-evidence roll-ups.

Synthetic observation fixtures use FAKE_* contrast and dataset identifiers exclusively.
"""

from __future__ import annotations

import collections
import gzip
import hashlib
import json
from pathlib import Path
import shutil
import sys

import numpy as np
import pandas as pd
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import feeds
from a4b._sqlite import sqlite3
from a4b.compiler import (
    CLAIM_COLUMNS,
    LINK_COLUMNS,
    PAPER_COLUMNS,
    compile_map,
    compile_set_evidence,
    render_question_view,
    render_set_evidence_view,
)
from a4b.models import LARGE_SHIFT_STATUS
from a4b.registry import Registry
from a4b.server.node_ids import is_valid_node_id
import pyarrow as pa
import pyarrow.parquet as pq

HUMAN = "NCBITaxon:9606"
MOUSE = "NCBITaxon:10090"
RAT = "NCBITaxon:10116"

MTOR_H, RPTOR_H, MLST8_H = "ENSG00000198793", "ENSG00000141564", "ENSG00000167965"
MTOR_M, RPTOR_M, MLST8_M = "ENSMUSG00000028991", "ENSMUSG00000025583", "ENSMUSG00000024142"
ATF4_M, ATF4_H = "ENSMUSG00000042406", "ENSG00000128272"
ASNS_M, ASNS_H = "ENSMUSG00000029752", "ENSG00000070669"
KPNA2_M1, KPNA2_M2, KPNA2_H = "ENSMUSG00000018362", "ENSMUSG00000066878", "ENSG00000182481"
TSC2_M = "ENSMUSG00000002496"
ATP6AP1_H, ATP6V0D1_H, ATP6V1C1_H = "ENSG00000071553", "ENSG00000159720", "ENSG00000155097"

RESTRICTED_PREFIXES = ("drugbank", "msigdb", "omim", "umls", "loinc", "cpt")


@pytest.fixture(scope="module")
def reg() -> Registry:
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("A4B_TAXONOMY_DIR", raising=False)
        yield Registry.load(REPO_ROOT)


@pytest.fixture(scope="module")
def manifest() -> dict:
    return yaml.safe_load((REPO_ROOT / "registry" / "registry_v1_sources.yaml").read_text(encoding="utf-8"))


def test_manifest_records_licences_and_open_core_layer_for_every_set_source(manifest: dict) -> None:
    by_key = {s["key"]: s for s in manifest["sources"]}
    required_set_keys = {
        "famplex_entities",
        "famplex_relations",
        "famplex_equivalences",
        "famplex_grounding",
        "complex_portal",
        "go",
        "goa_human",
        "reactome_pathways",
        "reactome_relations",
        "reactome_gmt",
        "cellosaurus",
    }
    assert required_set_keys <= set(by_key), f"Missing set sources: {required_set_keys - set(by_key)}"
    for key in required_set_keys:
        src = by_key[key]
        assert src["url"].startswith("https://"), key
        assert len(src["sha256"]) == 64, key
        assert src["release"] and src["retrieved"], key
        assert src["licence"] in {"CC0 1.0", "CC BY 4.0"}, (key, src["licence"])
        assert src["licence_layer"] == "open_core", (key, src.get("licence_layer"))
        assert src["licence_source"].startswith("https://") or "obo header" in src["licence_source"], key
        assert src.get("licence_quote"), f"{key} must record verbatim licence quote for review"

    for s in manifest["sources"]:
        low = s["key"].lower() + " " + s["url"].lower()
        assert not any(bad in low for bad in RESTRICTED_PREFIXES), f"Restricted source imported: {s['key']}"


def test_set_files_match_manifest_sha256_and_row_counts(manifest: dict) -> None:
    reg_dir = REPO_ROOT / "registry"
    for block_name, is_tsv in (("set_terms", False), ("set_members", True), ("parents", True)):
        block = manifest[block_name]
        path = reg_dir / block["file"]
        assert path.is_file() and not path.is_symlink()
        assert hashlib.sha256(path.read_bytes()).hexdigest() == block["sha256"]
        assert path.stat().st_size == block["bytes"]
        with gzip.open(path, "rt", encoding="utf-8") as f:
            n_lines = sum(1 for _ in f)
        expected = block["relations"] + 1 if is_tsv else block["terms"]
        assert n_lines == expected, (block_name, n_lines, expected)

    exclusions_path = reg_dir / "registry_v1_exclusions.tsv.gz"
    counts = collections.Counter()
    with gzip.open(exclusions_path, "rt", encoding="utf-8") as f:
        header = f.readline().rstrip("\n").split("\t")
        assert header == ["source", "record", "reason"]
        for line in f:
            src, _rec, reason = line.rstrip("\n").split("\t")
            counts[f"{src}: {reason}"] += 1
    assert dict(counts) == manifest["exclusions"]


def test_mtorc1_resolves_with_human_and_mouse_ortholog_members_and_b1_equivalence_boundaries(reg: Registry) -> None:
    hits = reg.lookup("mTORC1")
    hit_ids = [h["id"] for h in hits]
    assert "FPLX:mTORC1" in hit_ids
    assert "CPX-503" in hit_ids or "CPX-503" in [h["id"] for h in reg.lookup("mTORC1 complex")]
    assert "GO:0031931" in [h["id"] for h in reg.lookup("TORC1 complex")]

    cpx = reg.get("CPX-503")
    assert cpx is not None and cpx["type"] == "complex" and cpx["licence_layer"] == "open_core"
    human_members = reg.members_of("CPX-503")
    assert {m["gene_id"] for m in human_members} == {MTOR_H, RPTOR_H, MLST8_H}
    assert {m["symbol"] for m in human_members} == {"MTOR", "RPTOR", "MLST8"}
    assert all(m["stoichiometry"] == "2" and m["gene_match"] == "same_gene" for m in human_members)
    explicit_human = reg.members_of("CPX-503", taxon=HUMAN)
    assert {m["gene_id"] for m in explicit_human} == {MTOR_H, RPTOR_H, MLST8_H}
    assert all(m["gene_match"] == "same_gene" for m in explicit_human)

    # Declared FamPlex identity links connect FPLX:mTORC1 <-> GO:0031931 and CPX-560 <-> FPLX:ETC_complex_III <-> GO:0045275
    fplx_eq = {e["id"] for e in reg.equivalents_of("FPLX:mTORC1")}
    assert fplx_eq == {"GO:0031931"}
    assert {e["id"] for e in reg.equivalents_of("GO:0031931")} == {"FPLX:mTORC1"}
    etc_eq = {e["id"]: e for e in reg.equivalents_of("CPX-560")}
    assert {"FPLX:ETC_complex_III", "GO:0045275"} <= set(etc_eq)
    assert etc_eq["FPLX:ETC_complex_III"]["distance"] == 1
    assert etc_eq["GO:0045275"]["distance"] == 2

    # Complex Portal GO annotations are kept separate and NEVER transitively link unrelated complexes (B1 fix)
    assert reg.equivalents_of("CPX-1723") == []
    assert reg.equivalents_of("CPX-1724") == []
    assert reg.equivalents_of("GO:0090575") == []
    cpx_ann = reg.equivalents_of("CPX-503", include_annotations=True)
    assert any(e["id"] == "GO:0031931" and e["link_kind"] == "go_annotation" for e in cpx_ann)

    mouse_members = reg.members_of("CPX-503", taxon=MOUSE)
    assert {m["gene_id"] for m in mouse_members} == {MTOR_M, RPTOR_M, MLST8_M}
    assert {m["symbol"] for m in mouse_members} == {"Mtor", "Rptor", "Mlst8"}
    assert all(m["gene_match"] == "ortholog" and m["relation_type"] == "one2one" for m in mouse_members)

    fplx = reg.get("FPLX:mTORC1")
    assert fplx is not None and fplx["type"] == "complex" and fplx["licence_layer"] == "open_core"
    assert {MTOR_H, RPTOR_H} <= {m["gene_id"] for m in reg.members_of("FPLX:mTORC1")}


def test_v_atpase_resolves_with_obligate_and_paralog_subunits(reg: Registry) -> None:
    hits = reg.lookup("v-ATPase", kind={"complex", "cellular_component"})
    hit_ids = [h["id"] for h in hits]
    assert "CPX-2470" in hit_ids
    cpx = reg.get("CPX-2470")
    assert cpx is not None and cpx["type"] == "complex"
    members = reg.members_of("CPX-2470")
    member_genes = {m["gene_id"] for m in members}
    assert len(member_genes) >= 14
    assert {ATP6AP1_H, ATP6V0D1_H, ATP6V1C1_H} <= member_genes
    by_gene = {m["gene_id"]: m for m in members}
    assert by_gene[ATP6AP1_H]["member_role"] == "subunit"
    assert by_gene[ATP6V1C1_H]["member_role"] == "paralog_subunit"

    go_vatpase = reg.get("GO:0016471")
    assert go_vatpase is not None and go_vatpase["type"] == "cellular_component"
    assert len(reg.members_of("GO:0016471")) >= 10


@pytest.mark.parametrize(
    "query,expected_id,expected_type,expected_symbols",
    [
        ("AKT", "FPLX:AKT", "protein_family", {"AKT1", "AKT2", "AKT3"}),
        ("ERK", "FPLX:ERK", "protein_family", {"MAPK1", "MAPK3"}),
        ("ERK1/2", "FPLX:ERK", "protein_family", {"MAPK1", "MAPK3"}),
        ("NF-kB", "FPLX:NFkappaB", "complex", {"NFKB1", "NFKB2", "RELA", "RELB", "REL"}),
        ("NF-κB", "FPLX:NFkappaB", "complex", {"NFKB1", "NFKB2", "RELA", "RELB", "REL"}),
        ("AMPK", "FPLX:AMPK", "complex", {"PRKAA1", "PRKAA2", "PRKAB1", "PRKAB2", "PRKAG1", "PRKAG2", "PRKAG3"}),
        ("PKA", "FPLX:PKA", "complex", {"PRKACA", "PRKACB", "PRKAR1A", "PRKAR2A"}),
        ("MEK", "FPLX:MEK", "protein_family", {"MAP2K1", "MAP2K2"}),
        ("RAS", "FPLX:RAS", "protein_family", {"HRAS", "KRAS", "NRAS"}),
        ("LC3", "FPLX:MAP1LC3", "protein_family", {"MAP1LC3A", "MAP1LC3B"}),
    ],
)
def test_famplex_pilot_families_and_complexes_resolve_with_transitive_members(
    reg: Registry, query: str, expected_id: str, expected_type: str, expected_symbols: set[str]
) -> None:
    hits = reg.lookup(query, kind={"complex", "protein_family"})
    assert expected_id in [h["id"] for h in hits], (query, [h["id"] for h in hits])
    term = reg.get(expected_id)
    assert term is not None and term["type"] == expected_type
    symbols = {m["symbol"] for m in reg.members_of(expected_id)}
    assert expected_symbols <= symbols, (expected_id, symbols)


def test_go_and_reactome_processes_and_components_resolve_with_parents_and_members(reg: Registry) -> None:
    autophagy = reg.lookup("autophagy", kind="pathway_or_process")
    assert "GO:0006914" in [h["id"] for h in autophagy]
    assert len(reg.members_of("GO:0006914")) >= 50

    lysosome = reg.lookup("lysosome", kind="cellular_component")
    assert "GO:0005764" in [h["id"] for h in lysosome]
    assert len(reg.members_of("GO:0005764")) >= 100

    checkpoints = reg.lookup("Cell Cycle Checkpoints", kind="pathway_or_process")
    assert "R-HSA-69620" in [h["id"] for h in checkpoints]
    assert len(reg.members_of("R-HSA-69620")) >= 100

    mtorc1_pw = reg.get("R-HSA-166208")
    assert mtorc1_pw is not None and mtorc1_pw["type"] == "pathway_or_process"
    assert {"MTOR", "RPTOR", "MLST8", "EIF4EBP1"} <= {m["symbol"] for m in reg.members_of("R-HSA-166208")}

    parents = reg.parents_of("GO:0031931")
    assert parents and all(p["relation"] in {"is_a", "part_of"} for p in parents)
    fplx_parents = reg.parents_of("FPLX:ERK")
    assert any(p["id"] == "FPLX:MAPK" and p["relation"] == "is_a" for p in fplx_parents)
    bad_rels = reg._db.execute(
        "SELECT DISTINCT relation FROM term_parents WHERE relation NOT IN ('is_a', 'part_of')"
    ).fetchall()
    assert bad_rels == []


@pytest.mark.parametrize(
    "query,expected_id,expected_taxon",
    [
        ("MOLM-13", "CVCL_2119", HUMAN),
        ("MOLM13", "CVCL_2119", HUMAN),
        ("HEK293T", "CVCL_0063", HUMAN),
        ("HeLa", "CVCL_0030", HUMAN),
        ("HEK293", "CVCL_0045", HUMAN),
        ("H9c2", "CVCL_0286", RAT),
        ("U-2 OS", "CVCL_0042", HUMAN),
        ("RH-30", "CVCL_0041", HUMAN),
    ],
)
def test_cellosaurus_pilot_cell_lines_resolve_with_species_taxon(
    reg: Registry, query: str, expected_id: str, expected_taxon: str
) -> None:
    hits = reg.lookup(query, kind="cell_line")
    assert expected_id in [h["id"] for h in hits], (query, [h["id"] for h in hits])
    term = reg.get(expected_id)
    assert term is not None and term["type"] == "cell_line"
    assert term.get("taxon") == expected_taxon


def test_sets_containing_resolves_mouse_genes_to_human_keyed_sets(reg: Registry) -> None:
    with pytest.raises(ValueError, match="set_types"):
        reg.sets_containing(RPTOR_M, set_types=set())

    rptor_sets = reg.sets_containing(RPTOR_M, set_types={"complex"})
    set_ids = {s["set_id"] for s in rptor_sets}
    assert {"CPX-503", "FPLX:mTORC1"} <= set_ids
    assert all(s["set_type"] == "complex" for s in rptor_sets)
    assert all(s["gene_match"] == "ortholog" and s["human_gene_id"] == RPTOR_H for s in rptor_sets)

    all_rptor_types = {s["set_type"] for s in reg.sets_containing(RPTOR_M)}
    assert {"complex", "pathway_or_process"} <= all_rptor_types

    tsc2_sets = reg.sets_containing(TSC2_M, set_types={"complex"})
    assert "CPX-6142" in {s["set_id"] for s in tsc2_sets}
    assert all(s["set_type"] == "complex" for s in tsc2_sets)


def test_seed_and_compara_duplicate_orthologs_are_deduplicated_in_sets_and_rollup(reg: Registry) -> None:
    for mouse_gid, human_gid in ((ATF4_M, ATF4_H), (ASNS_M, ASNS_H)):
        raw_orths = [r for r in reg.orthologs_of(mouse_gid) if r.get("target") == human_gid]
        assert len(raw_orths) == 1
        sets = reg.sets_containing(mouse_gid)
        assert sets
        pairs = [(s["set_id"], s["source"]) for s in sets]
        assert len(pairs) == len(set(pairs)), f"Duplicate (set_id, source) in sets_containing({mouse_gid})"
        assert all(s["relation_type"] == "one2one" and s["is_high_confidence"] is True for s in sets)

    obs_atf4 = pd.DataFrame([_obs_row("FAKE_CONTRAST_ATF4_MOUSE", ATF4_M, 2.0, 0.2, 1e-5, 1e-4)])
    rollup = compile_set_evidence("CPX-6521", obs_atf4, reg=reg)
    (c,) = rollup["by_contrast"]
    assert c["n_total_members"] == 1
    assert c["n_measured_members"] == 1
    assert c["n_measured_features"] == 1
    assert len(c["measured_members"]) == 1
    assert c["n_significant_q05"] == 1 and c["n_up_q05"] == 1 and c["n_down_q05"] == 0
    assert c["measured_members"][0]["ortholog_relation_type"] == "one2one"
    assert c["measured_members"][0]["is_high_confidence_ortholog"] is True
    rendered = render_set_evidence_view(rollup)
    assert "1/1 canonical members measured (0 unmeasured; coverage=100.0%; q<0.05: 1 [1 up, 0 down])" in rendered


def test_parents_of_and_children_of_relations_seed_symmetry_and_empty_guard(reg: Registry) -> None:
    with pytest.raises(ValueError, match="relations"):
        reg.parents_of("GO:0031931", relations=set())
    with pytest.raises(ValueError, match="relations"):
        reg.children_of("GO:0008150", relations=set())

    hep_partof = reg.parents_of("CL:0000182", relations={"part_of"})
    assert any(p["id"] == "UBERON:0002107" and p["relation"] == "part_of" for p in hep_partof)

    hep_isa = reg.parents_of("CL:0000182", relations={"is_a"})
    assert hep_isa and all(p["relation"] == "is_a" and p["id"] != "UBERON:0002107" for p in hep_isa)

    liver_partof_children = reg.children_of("UBERON:0002107", relations={"part_of"})
    assert any(c["id"] == "CL:0000182" and c["relation"] == "part_of" for c in liver_partof_children)

    liver_isa_children = reg.children_of("UBERON:0002107", relations={"is_a"})
    assert all(c["relation"] == "is_a" and c["id"] != "CL:0000182" for c in liver_isa_children)

    mapk_children = reg.children_of("FPLX:MAPK", relations={"is_a"})
    assert any(c["id"] == "FPLX:ERK" for c in mapk_children)


def test_lookup_kind_filter_and_gene_priority(reg: Registry) -> None:
    with pytest.raises(ValueError, match="kind must be one of"):
        reg.lookup("mTORC1", kind="FAKE_kind")
    with pytest.raises(ValueError, match="kind must not be empty"):
        reg.lookup("mTORC1", kind=set())

    only_complex = reg.lookup("mTOR", kind="complex")
    assert only_complex and all(h["type"] == "complex" for h in only_complex)

    # Exact gene symbol lookups rank the species' gene ahead of set terms and cell lines
    taf11_h = reg.lookup("TAF11", taxon=HUMAN, limit=5)
    assert taf11_h[0]["type"] == "gene" and taf11_h[0]["taxon"] == HUMAN
    taf11_any = reg.lookup("TAF11", limit=5)
    assert taf11_any[0]["type"] == "gene" and taf11_any[0]["taxon"] == HUMAN
    gm_m = reg.lookup("Gm10156", taxon=MOUSE, limit=5)
    assert gm_m[0]["type"] == "gene" and gm_m[0]["taxon"] == MOUSE
    smc1_y = reg.lookup("SMC1", taxon="NCBITaxon:4932", limit=5)
    assert smc1_y[0]["type"] == "gene" and smc1_y[0]["taxon"] == "NCBITaxon:4932"


def test_multi_gene_histone_accessions_and_go_true_path_closure(reg: Registry) -> None:
    h4_genes = {
        "ENSG00000158406", "ENSG00000197061", "ENSG00000197238", "ENSG00000197837", "ENSG00000270276",
        "ENSG00000270882", "ENSG00000273542", "ENSG00000274618", "ENSG00000275126", "ENSG00000276180",
        "ENSG00000276966", "ENSG00000277157", "ENSG00000278637", "ENSG00000278705",
    }
    for sid in ("CPX-5647", "GO:0000786"):
        assert h4_genes <= {m["gene_id"] for m in reg.members_of(sid)}

    assert len(reg.members_of("GO:0016471")) >= 28
    assert len(reg.members_of("GO:0006914")) >= 239
    assert len(reg.members_of("GO:0005764")) >= 764
    vatpase_children = reg.children_of("GO:0016471", relations={"is_a", "part_of"})
    assert vatpase_children
    parent_genes = {m["gene_id"] for m in reg.members_of("GO:0016471")}
    for ch in vatpase_children:
        assert {m["gene_id"] for m in reg.members_of(ch["id"])} <= parent_genes


def _obs_row(
    contrast_id: str,
    feature_id: str,
    effect: float,
    se: float,
    p_val: float,
    q_val: float,
    *,
    model_id: str = "m1_replicate_adjusted",
    model_status: str = "estimable",
    normalization_flag: str | None = None,
    observation_kind: str = "replicate_model",
    source_tier: str = "replicate_model",
    n_case: int = 4,
    n_ref: int = 4,
    measured: bool = True,
) -> dict:
    row = {
        "contrast_id": contrast_id,
        "model_id": model_id,
        "model_status": model_status,
        "observation_kind": observation_kind,
        "source_tier": source_tier,
        "feature_id": feature_id,
        "effect": np.float32(effect),
        "effect_metric": "log2FC",
        "std_error": np.float32(se),
        "p_value": np.float32(p_val),
        "q_value": np.float32(q_val),
        "z_stat": np.float32(effect / se if (np.isfinite(effect) and np.isfinite(se) and se > 0) else 0.0),
        "n_units_case": np.int32(n_case),
        "n_units_ref": np.int32(n_ref),
        "measured": measured,
    }
    if normalization_flag is not None:
        row["normalization_flag"] = normalization_flag
    return row


def test_compiled_set_rollup_complete_mouse_mtorc1_via_orthologs(reg: Registry) -> None:
    obs = pd.DataFrame(
        [
            _obs_row("FAKE_CONTRAST_MOUSE_MTORC1", MTOR_M, -1.25, 0.18, 1.2e-5, 4.0e-4, n_case=5, n_ref=5),
            _obs_row("FAKE_CONTRAST_MOUSE_MTORC1", RPTOR_M, -1.80, 0.22, 3.5e-6, 1.5e-4, n_case=5, n_ref=5),
            _obs_row("FAKE_CONTRAST_MOUSE_MTORC1", MLST8_M, -0.95, 0.20, 8.0e-4, 1.2e-2, n_case=5, n_ref=5),
        ]
    )
    rollup = compile_set_evidence("CPX-503", obs, reg=reg)
    assert rollup["set_id"] == "CPX-503" and rollup["set_type"] == "complex"
    assert rollup["n_total_members"] == 3
    (c,) = rollup["by_contrast"]
    assert c["contrast_id"] == "FAKE_CONTRAST_MOUSE_MTORC1"
    assert c["n_measured_members"] == 3 and c["n_unmeasured_members"] == 0
    assert c["completeness"] == "complete" and c["coverage_fraction"] == pytest.approx(1.0)
    assert c["unmeasured_members"] == []
    assert {m["feature_id"] for m in c["measured_members"]} == {MTOR_M, RPTOR_M, MLST8_M}
    assert {m["human_gene_id"] for m in c["measured_members"]} == {MTOR_H, RPTOR_H, MLST8_H}
    assert c["n_significant_q05"] == 3 and c["n_down_q05"] == 3 and c["n_up_q05"] == 0

    rendered = render_set_evidence_view(rollup)
    assert "CPX-503 (mTORC1 complex)" in rendered
    assert "3/3 canonical members measured (0 unmeasured;" in rendered
    assert "Rptor" in rendered and "RPTOR" in rendered


def test_compiled_set_rollup_partial_vatpase_names_unmeasured_subunits(reg: Registry) -> None:
    obs = pd.DataFrame(
        [
            _obs_row("FAKE_CONTRAST_VATPASE_SINGLE", ATP6V1C1_H, -1.40, 0.25, 2.0e-4, 5.0e-3, n_case=3, n_ref=3),
        ]
    )
    rollup = compile_set_evidence("CPX-2470", obs, reg=reg)
    n_total = rollup["n_total_members"]
    assert n_total >= 14
    (c,) = rollup["by_contrast"]
    assert c["n_measured_members"] == 1
    assert c["n_unmeasured_members"] == n_total - 1
    assert c["completeness"] == "partial"
    assert c["coverage_fraction"] == pytest.approx(1.0 / n_total)
    unmeasured_ids = {u["human_gene_id"] for u in c["unmeasured_members"]}
    assert {ATP6AP1_H, ATP6V0D1_H} <= unmeasured_ids
    assert ATP6V1C1_H not in unmeasured_ids

    rendered = render_set_evidence_view(rollup)
    assert f"1/{n_total} canonical members measured ({n_total - 1} unmeasured;" in rendered
    assert "[partial]" in rendered.lower()
    assert "ATP6AP1" in rendered and "ATP6V0D1" in rendered


def test_duplicate_contrast_model_feature_rows_raise_loudly(reg: Registry) -> None:
    obs_dup = pd.DataFrame(
        [
            _obs_row("FAKE_CONTRAST_DUP", MTOR_H, -1.50, 0.20, 1e-5, 1e-4),
            _obs_row("FAKE_CONTRAST_DUP", MTOR_H, 1.50, 0.20, 1e-5, 1e-4),
        ]
    )
    with pytest.raises(ValueError, match="Duplicate observation rows"):
        compile_set_evidence("CPX-503", obs_dup, reg=reg)


def test_many2one_ortholog_paralogs_report_consistent_canonical_member_counts(reg: Registry) -> None:
    obs_concordant = pd.DataFrame(
        [
            _obs_row("FAKE_CONTRAST_M2O", KPNA2_M1, 1.40, 0.20, 1e-4, 1e-3),
            _obs_row("FAKE_CONTRAST_M2O", KPNA2_M2, 0.80, 0.20, 2e-4, 2e-3),
        ]
    )
    rollup = compile_set_evidence("CPX-1027", obs_concordant, reg=reg)
    (c,) = rollup["by_contrast"]
    assert c["n_total_members"] == 2
    assert c["n_measured_members"] == 1
    assert c["n_measured_features"] == 2
    assert len(c["measured_members"]) == 2
    assert {m["human_gene_id"] for m in c["measured_members"]} == {KPNA2_H}
    assert c["n_significant_q05"] == 1
    assert c["n_up_q05"] == 1 and c["n_down_q05"] == 0 and c["n_discordant_q05"] == 0
    assert c["median_effect_measured"] == pytest.approx(1.10)
    rendered = render_set_evidence_view(rollup)
    assert (
        "1/2 canonical members measured across 2 ortholog features "
        "(1 unmeasured; coverage=50.0%; q<0.05: 1 [1 up, 0 down])"
    ) in rendered

    obs_discordant = pd.DataFrame(
        [
            _obs_row("FAKE_CONTRAST_M2O_DISC", KPNA2_M1, 1.40, 0.20, 1e-4, 1e-3),
            _obs_row("FAKE_CONTRAST_M2O_DISC", KPNA2_M2, -1.40, 0.20, 1e-4, 1e-3),
        ]
    )
    disc_rollup = compile_set_evidence("CPX-1027", obs_discordant, reg=reg)
    (dc,) = disc_rollup["by_contrast"]
    assert dc["n_measured_members"] == 1 and dc["n_significant_q05"] == 1
    assert dc["n_up_q05"] == 0 and dc["n_down_q05"] == 0 and dc["n_discordant_q05"] == 1
    assert "q<0.05: 1 [0 up, 0 down, 1 discordant]" in render_set_evidence_view(disc_rollup)


def test_compiled_set_rollup_excludes_author_summary_and_uncertain_normalization(reg: Registry) -> None:
    obs = pd.DataFrame(
        [
            _obs_row(
                "FAKE_CONTRAST_AUTHOR_MODEL",
                MTOR_H,
                -2.50,
                0.10,
                1e-8,
                1e-7,
                model_id="author_reported_summary",
                observation_kind="replicate_model",
                source_tier="replicate_model",
            ),
            _obs_row(
                "FAKE_CONTRAST_AUTHOR_KIND",
                MTOR_H,
                -2.10,
                0.10,
                1e-8,
                1e-7,
                model_id="m1_replicate_adjusted",
                observation_kind="author_summary",
                source_tier="replicate_model",
            ),
            _obs_row(
                "FAKE_CONTRAST_AUTHOR_TIER",
                MTOR_H,
                -1.80,
                0.10,
                1e-8,
                1e-7,
                model_id="m1_replicate_adjusted",
                observation_kind="replicate_model",
                source_tier="author_summary",
            ),
            _obs_row(
                "FAKE_CONTRAST_SHIFTED_STATUS",
                RPTOR_H,
                -1.90,
                0.20,
                1e-5,
                1e-4,
                model_status=LARGE_SHIFT_STATUS,
            ),
            _obs_row(
                "FAKE_CONTRAST_SHIFTED_FLAG",
                RPTOR_H,
                -1.60,
                0.20,
                1e-5,
                1e-4,
                model_status="estimable",
                normalization_flag="large_one_way_shift",
            ),
            _obs_row(
                "FAKE_CONTRAST_NODEF_FLAG",
                RPTOR_H,
                -1.40,
                0.20,
                1e-5,
                1e-4,
                model_status="estimable",
                normalization_flag="no_defensible_method",
            ),
            _obs_row(
                "FAKE_CONTRAST_UNRELATED_AUTHOR",
                ASNS_H,
                2.00,
                0.20,
                1e-6,
                1e-5,
                model_id="author_reported_summary",
            ),
            _obs_row(
                "FAKE_CONTRAST_UNRELATED_SHIFT",
                ASNS_H,
                2.00,
                0.20,
                1e-6,
                1e-5,
                model_status=LARGE_SHIFT_STATUS,
            ),
            _obs_row(
                "FAKE_CONTRAST_CLEAN",
                MLST8_H,
                0.85,
                0.15,
                1e-4,
                2e-3,
                normalization_flag="methods_disagree",
            ),
        ]
    )
    rollup = compile_set_evidence("CPX-503", obs, reg=reg)
    assert rollup["n_author_summary_rows_excluded"] == 3
    assert rollup["n_normalization_uncertain_rows_withheld"] == 3
    assert [c["contrast_id"] for c in rollup["by_contrast"]] == ["FAKE_CONTRAST_CLEAN"]
    assert [m["human_gene_id"] for m in rollup["by_contrast"][0]["measured_members"]] == [MLST8_H]

    for kwargs in (
        {"model_id": "author_reported_summary", "observation_kind": "replicate_model", "source_tier": "replicate_model"},
        {"model_id": "m1_replicate_adjusted", "observation_kind": "author_summary", "source_tier": "replicate_model"},
        {"model_id": "m1_replicate_adjusted", "observation_kind": "replicate_model", "source_tier": "author_summary"},
    ):
        single = compile_set_evidence("CPX-503", pd.DataFrame([_obs_row("FAKE_SINGLE_AUTH", MTOR_H, -1.5, 0.2, 1e-5, 1e-4, **kwargs)]), reg=reg)
        assert single["n_author_summary_rows_excluded"] == 1
        assert single["by_contrast"] == []

    for kwargs in (
        {"model_status": LARGE_SHIFT_STATUS},
        {"model_status": "estimable", "normalization_flag": "large_one_way_shift"},
        {"model_status": "estimable", "normalization_flag": "no_defensible_method"},
    ):
        single = compile_set_evidence("CPX-503", pd.DataFrame([_obs_row("FAKE_SINGLE_UNC", MTOR_H, -1.5, 0.2, 1e-5, 1e-4, **kwargs)]), reg=reg)
        assert single["n_normalization_uncertain_rows_withheld"] == 1
        assert single["by_contrast"] == []

    with pytest.raises(ValueError, match="recomputed replicate-level"):
        compile_set_evidence("CPX-503", obs, reg=reg, model_id="author_reported_summary")


def test_compile_set_evidence_filters_unmeasured_nonfinite_fdr_contrast_source_and_storage_formats(
    reg: Registry, tmp_path: Path
) -> None:
    obs_mixed = pd.DataFrame(
        [
            _obs_row("FAKE_C_UNMEAS", MTOR_H, -1.5, 0.2, 1e-5, 1e-4, measured=False),
            _obs_row("FAKE_C_NONFIN", MTOR_H, float("nan"), 0.2, 0.01, 0.02),
            _obs_row("FAKE_C_NONFIN", RPTOR_H, float("inf"), 0.2, 0.01, 0.02),
            _obs_row("FAKE_C_NONFIN", MLST8_H, 1.2, 0.2, float("nan"), 0.02),
            _obs_row("FAKE_C_NOMINAL_ONLY", MTOR_H, 1.3, 0.3, 0.004, 0.18),
            _obs_row("FAKE_C_SIG", RPTOR_H, -1.7, 0.2, 1e-5, 2e-3),
            _obs_row("FAKE_C_SIG", MTOR_H, -2.2, 0.2, 1e-6, 1e-4, model_id="m0_author"),
            _obs_row("FAKE_C_SIG", MLST8_H, float("nan"), 0.2, 0.01, 0.02),
        ]
    )
    rollup = compile_set_evidence("CPX-503", obs_mixed, reg=reg)
    assert rollup["n_nonfinite_member_rows_dropped"] == 4
    by_cid = {c["contrast_id"]: c for c in rollup["by_contrast"]}
    assert set(by_cid) == {"FAKE_C_NOMINAL_ONLY", "FAKE_C_SIG"}
    assert by_cid["FAKE_C_NOMINAL_ONLY"]["n_measured_members"] == 1
    assert by_cid["FAKE_C_NOMINAL_ONLY"]["n_significant_q05"] == 0
    assert by_cid["FAKE_C_NOMINAL_ONLY"]["n_up_q05"] == 0
    assert by_cid["FAKE_C_NOMINAL_ONLY"]["measured_members"][0]["significant_q05"] is False
    assert [m["human_gene_id"] for m in by_cid["FAKE_C_SIG"]["measured_members"]] == [RPTOR_H]
    assert by_cid["FAKE_C_SIG"]["n_non_estimable_rows"] == 1
    assert [m["human_gene_id"] for m in by_cid["FAKE_C_SIG"]["non_estimable_members"]] == [MLST8_H]
    assert by_cid["FAKE_C_SIG"]["non_estimable_members"][0]["reason"] == "non_finite_effect_or_p_value"
    assert "4 non-finite member rows excluded" in render_set_evidence_view(rollup)
    assert "Non-estimable (1): MLST8" in render_set_evidence_view(rollup)

    only_sig = compile_set_evidence("CPX-503", obs_mixed, reg=reg, contrast_id="FAKE_C_SIG")
    assert [c["contrast_id"] for c in only_sig["by_contrast"]] == ["FAKE_C_SIG"]

    assert compile_set_evidence("CPX-503", obs_mixed, reg=reg, member_source="complex_portal")["n_total_members"] == 3
    empty_src = compile_set_evidence("CPX-503", obs_mixed, reg=reg, member_source="famplex")
    assert empty_src["n_total_members"] == 0 and empty_src["by_contrast"] == []

    clean_df = pd.DataFrame([_obs_row("FAKE_C_STORAGE", MTOR_H, -1.1, 0.2, 1e-4, 1e-3)])
    pq_file = tmp_path / "obs.parquet"
    pq.write_table(pa.Table.from_pandas(clean_df, preserve_index=False), pq_file)
    assert compile_set_evidence("CPX-503", pq_file, reg=reg)["by_contrast"][0]["n_measured_members"] == 1

    pq_dir = tmp_path / "pq_dir"
    pq_dir.mkdir()
    pq.write_table(pa.Table.from_pandas(clean_df, preserve_index=False), pq_dir / "part0.parquet")
    assert compile_set_evidence("CPX-503", pq_dir, reg=reg)["by_contrast"][0]["n_measured_members"] == 1

    db_file = tmp_path / "obs.sqlite"
    conn = sqlite3.connect(db_file)
    try:
        clean_df.to_sql("observations", conn, index=False)
    finally:
        conn.close()
    assert compile_set_evidence("CPX-503", db_file, reg=reg)["by_contrast"][0]["n_measured_members"] == 1

    sym_file = tmp_path / "sym.parquet"
    sym_file.symlink_to(pq_file)
    with pytest.raises(ValueError, match="symlink"):
        compile_set_evidence("CPX-503", sym_file, reg=reg)

    sym_dir = tmp_path / "sym_dir"
    sym_dir.mkdir()
    (sym_dir / "part.parquet").symlink_to(pq_file)
    with pytest.raises(ValueError, match="symlink"):
        compile_set_evidence("CPX-503", sym_dir, reg=reg)

    with pytest.raises(FileNotFoundError):
        compile_set_evidence("CPX-503", tmp_path / "does_not_exist.parquet", reg=reg)


def test_render_question_view_includes_member_backed_set_rollup(reg: Registry, tmp_path: Path) -> None:
    db_path = tmp_path / "question_view.sqlite"
    ents = pd.DataFrame(
        [
            {"id": "CPX-503", "name": "mTORC1 complex", "type": "complex"},
            {"id": MTOR_H, "name": "MTOR", "type": "gene"},
            {"id": RPTOR_H, "name": "RPTOR", "type": "gene"},
            {"id": MLST8_H, "name": "MLST8", "type": "gene"},
            {"id": ASNS_H, "name": "ASNS", "type": "gene"},
        ]
    )
    papers = pd.DataFrame(
        [{"paper_id": "FAKE_PAPER_1", "title": "Synthetic paper", "year": 2026, "access_status": "open", "retracted": False}],
        columns=PAPER_COLUMNS,
    )
    claims = pd.DataFrame(
        [
            {
                "claim_id": "FAKE_CL_1",
                "paper_id": "FAKE_PAPER_1",
                "subject_json": "{}",
                "predicate": "inhibits",
                "object_id": "CPX-503",
                "direction": "decrease",
                "magnitude": None,
                "reported_stats_json": None,
                "context_id": "ctx1",
                "backed_by": "exp1",
                "quote_or_anchor": "synthetic anchor",
                "verification_status": "machine_verified",
            }
        ],
        columns=CLAIM_COLUMNS,
    )
    links = pd.DataFrame([], columns=LINK_COLUMNS)
    obs = pd.DataFrame(
        [
            {**_obs_row("FAKE_CONTRAST_QV", MTOR_H, -1.3, 0.2, 1e-5, 1e-4), "specificity_score": 4.2, "is_generic_responder": False},
            {**_obs_row("FAKE_CONTRAST_QV", RPTOR_H, -1.6, 0.2, 1e-6, 1e-5), "specificity_score": 5.1, "is_generic_responder": False},
            {
                **_obs_row("FAKE_CONTRAST_QV_SHIFT", ASNS_H, 2.1, 0.2, 1e-6, 1e-5, model_status=LARGE_SHIFT_STATUS),
                "specificity_score": 3.0,
                "is_generic_responder": False,
            },
            {
                **_obs_row("FAKE_CONTRAST_QV_AUTH", ASNS_H, 2.1, 0.2, 1e-6, 1e-5, model_id="author_reported_summary"),
                "specificity_score": 3.0,
                "is_generic_responder": False,
            },
        ]
    )
    conn = sqlite3.connect(db_path)
    try:
        ents.to_sql("entities", conn, index=False)
        papers.to_sql("papers", conn, index=False)
        claims.to_sql("claims", conn, index=False)
        links.to_sql("links", conn, index=False)
        obs.to_sql("observations", conn, index=False)
    finally:
        conn.close()

    view = render_question_view(db_path, target_feature_id="CPX-503")
    assert "4. MEMBER-BACKED SET EVIDENCE ROLL-UP:" in view
    sec4 = view.split("4. MEMBER-BACKED SET EVIDENCE ROLL-UP:", 1)[1]
    assert "2/3 canonical members measured (1 unmeasured; coverage=66.7%; q<0.05: 2 [0 up, 2 down])" in sec4
    assert "MLST8" in sec4
    assert "author_reported_summary rows excluded" not in sec4
    assert f"{LARGE_SHIFT_STATUS} rows withheld" not in sec4


def _tamper_mini(
    mini_built: Path,
    dest: Path,
    *,
    extra_sets: list[dict] = (),
    extra_members: list[str] = (),
    extra_parents: list[str] = (),
) -> Path:
    shutil.copytree(mini_built, dest, ignore=shutil.ignore_patterns("build", "registry_v1_taxonomy.jsonl.gz"))
    manifest_path = dest / "registry_v1_sources.yaml"
    m = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))

    if extra_sets:
        sets_path = dest / "registry_v1_sets.jsonl.gz"
        with gzip.open(sets_path, "rt", encoding="utf-8") as f:
            lines = f.read().splitlines()
        with gzip.open(sets_path, "wt", encoding="utf-8") as f:
            f.write("\n".join([*lines, *(json.dumps(s, separators=(",", ":")) for s in extra_sets)]) + "\n")
        m["set_terms"]["sha256"] = hashlib.sha256(sets_path.read_bytes()).hexdigest()
        m["set_terms"]["terms"] += len(extra_sets)

    if extra_members:
        members_path = dest / "registry_v1_set_members.tsv.gz"
        with gzip.open(members_path, "rt", encoding="utf-8") as f:
            lines = f.read().splitlines()
        with gzip.open(members_path, "wt", encoding="utf-8") as f:
            f.write("\n".join([*lines, *extra_members]) + "\n")
        m["set_members"]["sha256"] = hashlib.sha256(members_path.read_bytes()).hexdigest()
        m["set_members"]["relations"] += len(extra_members)

    if extra_parents:
        parents_path = dest / "registry_v1_parents.tsv.gz"
        with gzip.open(parents_path, "rt", encoding="utf-8") as f:
            lines = f.read().splitlines()
        with gzip.open(parents_path, "wt", encoding="utf-8") as f:
            f.write("\n".join([*lines, *extra_parents]) + "\n")
        m["parents"]["sha256"] = hashlib.sha256(parents_path.read_bytes()).hexdigest()
        m["parents"]["relations"] += len(extra_parents)

    manifest_path.write_text(yaml.safe_dump(m, sort_keys=False), encoding="utf-8")
    return dest


def test_licence_layer_equivalences_propagation_and_lookup_guards(mini_built: Path, tmp_path: Path) -> None:
    data = _tamper_mini(
        mini_built,
        tmp_path / "reg",
        extra_sets=[
            {
                "id": "FAKE_SET:SA_COMPLEX",
                "type": "complex",
                "name": "Synthetic share-alike complex",
                "source": "fake_sa 1.0",
                "licence": "CC BY-SA 4.0",
                "licence_layer": "share_alike",
                "synonyms": [],
                "xrefs": ["FPLX:mTORC1"],
            },
            {
                "id": "FAKE_SET:OPEN_SET_SA_EDGE",
                "type": "complex",
                "name": "Open set with share-alike member edge",
                "source": "fake_open 1.0",
                "licence": "CC0 1.0",
                "licence_layer": "open_core",
                "synonyms": [],
            },
            {
                "id": "FAKE_SET:SA_SET_OPEN_EDGE",
                "type": "complex",
                "name": "Share-alike set with open member edge",
                "source": "fake_sa 1.0",
                "licence": "CC BY-SA 4.0",
                "licence_layer": "share_alike",
                "synonyms": [],
            },
            {
                "id": "FAKE_SET:EQ_CHAIN_A",
                "type": "complex",
                "name": "MTOR",
                "source": "fake_open 1.0",
                "licence": "CC0 1.0",
                "licence_layer": "open_core",
                "synonyms": [],
                "xrefs": ["FAKE_SET:EQ_CHAIN_B", "FAKE_SET:EQ_SA_BRIDGE"],
            },
            {
                "id": "FAKE_SET:EQ_CHAIN_B",
                "type": "complex",
                "name": "Synthetic chain B",
                "source": "fake_open 1.0",
                "licence": "CC0 1.0",
                "licence_layer": "open_core",
                "synonyms": [],
                "xrefs": ["FAKE_SET:EQ_CHAIN_C"],
            },
            {
                "id": "FAKE_SET:EQ_CHAIN_C",
                "type": "complex",
                "name": "Synthetic chain C",
                "source": "fake_open 1.0",
                "licence": "CC0 1.0",
                "licence_layer": "open_core",
                "synonyms": [],
            },
            {
                "id": "FAKE_SET:EQ_SA_BRIDGE",
                "type": "complex",
                "name": "Synthetic share-alike bridge",
                "source": "fake_sa 1.0",
                "licence": "CC BY-SA 4.0",
                "licence_layer": "share_alike",
                "synonyms": [],
                "xrefs": ["FAKE_SET:EQ_BEHIND_SA"],
            },
            {
                "id": "FAKE_SET:EQ_BEHIND_SA",
                "type": "complex",
                "name": "Synthetic behind share-alike",
                "source": "fake_open 1.0",
                "licence": "CC0 1.0",
                "licence_layer": "open_core",
                "synonyms": [],
            },
            {
                "id": "GO:9990010",
                "type": "pathway_or_process",
                "name": "Synthetic share-alike GO parent",
                "source": "go test",
                "licence": "CC BY-SA 4.0",
                "licence_layer": "share_alike",
                "synonyms": [],
            },
            {
                "id": "GO:9990011",
                "type": "pathway_or_process",
                "name": "Synthetic open GO child under share-alike parent",
                "source": "go test",
                "licence": "CC0 1.0",
                "licence_layer": "open_core",
                "synonyms": [],
            },
            {
                "id": "GO:9990012",
                "type": "pathway_or_process",
                "name": "Synthetic share-alike GO seed with open edge",
                "source": "go test",
                "licence": "CC BY-SA 4.0",
                "licence_layer": "share_alike",
                "synonyms": [],
            },
            {
                "id": "GO:9990013",
                "type": "pathway_or_process",
                "name": "Synthetic open GO seed with share-alike edge",
                "source": "go test",
                "licence": "CC0 1.0",
                "licence_layer": "open_core",
                "synonyms": [],
            },
            {
                "id": "FAKE_SET:OPEN_WITH_SA_GO_ANN",
                "type": "complex",
                "name": "Open complex with share-alike GO annotation",
                "source": "fake_open 1.0",
                "licence": "CC0 1.0",
                "licence_layer": "open_core",
                "synonyms": [],
                "go_annotations": ["GO:9990010"],
            },
            {
                "id": "AAA_FAKE:COLLIDE_SET",
                "type": "complex",
                "name": "test disease",
                "source": "fake_open 1.0",
                "licence": "CC0 1.0",
                "licence_layer": "open_core",
                "synonyms": ["MTOR"],
            },
            {
                "id": "AAA_FAKE:COLLIDE_CELL",
                "type": "cell_line",
                "taxon": HUMAN,
                "name": "MTOR",
                "source": "fake_open 1.0",
                "licence": "CC0 1.0",
                "licence_layer": "open_core",
                "synonyms": ["CELL_ONLY_TIME"],
            },
        ],
        extra_members=[
            f"FAKE_SET:SA_COMPLEX\t{MTOR_H}\tsubunit\t1\tfake_sa\t1.0\tCC BY-SA 4.0\tshare_alike",
            f"FAKE_SET:OPEN_SET_SA_EDGE\t{MTOR_H}\tsubunit\t1\tfake_sa\t1.0\tCC BY-SA 4.0\tshare_alike",
            f"FAKE_SET:SA_SET_OPEN_EDGE\t{MTOR_H}\tsubunit\t1\tfake_open\t1.0\tCC0 1.0\topen_core",
            f"CPX-503\t{MTOR_H}\ttransitive_partof\t\tfake_open\t1.0\tCC0 1.0\topen_core",
            f"GO:9990011\t{MLST8_H}\tannotated_gene\t\tgoa_human\t2026-05-21\tCC BY 4.0\topen_core",
            f"GO:0032008\t{MTOR_H}\tannotated_gene\t\tgoa_human\t2026-05-21\tCC BY 4.0\topen_core",
            "GO:9990012\tENSG00000999002\tannotated_gene\t\tgoa_sa_set\t2026-05-21\tCC BY-SA 4.0\topen_core",
            "GO:9990013\tENSG00000999002\tannotated_gene\t\tgoa_sa_edge\t2026-05-21\tCC BY-SA 4.0\tshare_alike",
        ],
        extra_parents=[
            "GO:9990010\tGO:0008150\tis_a",
            "GO:9990011\tGO:9990010\tis_a",
            "GO:9990012\tGO:0008150\tis_a",
            "GO:9990013\tGO:0008150\tis_a",
            "FPLX:mTORC1\tFAKE_SET:SA_COMPLEX\tis_a",
            "FAKE_SET:SA_COMPLEX\tGO:0008150\tis_a",
        ],
    )

    custom_reg = Registry.load(REPO_ROOT, data_dir=data)
    # 1. Licence layer guards on members_of & sets_containing
    assert custom_reg.members_of("FAKE_SET:SA_COMPLEX", allowed_layers=("open_core",)) == []
    assert custom_reg.members_of("FAKE_SET:OPEN_SET_SA_EDGE", allowed_layers=("open_core",)) == []
    assert custom_reg.members_of("FAKE_SET:OPEN_SET_SA_EDGE", taxon=MOUSE, allowed_layers=("open_core",)) == []
    assert custom_reg.members_of("FAKE_SET:SA_SET_OPEN_EDGE", allowed_layers=("open_core",)) == []
    assert len(custom_reg.members_of("FAKE_SET:SA_COMPLEX", allowed_layers=("open_core", "share_alike"))) == 1
    assert len(custom_reg.members_of("FAKE_SET:OPEN_SET_SA_EDGE", allowed_layers=("open_core", "share_alike"))) == 1
    assert len(custom_reg.members_of("FAKE_SET:OPEN_SET_SA_EDGE", taxon=MOUSE, allowed_layers=("open_core", "share_alike"))) == 2
    assert len(custom_reg.members_of("FAKE_SET:SA_SET_OPEN_EDGE", allowed_layers=("open_core", "share_alike"))) == 1

    open_sets_h = {s["set_id"] for s in custom_reg.sets_containing(MTOR_H, allowed_layers=("open_core",))}
    open_sets_m = {s["set_id"] for s in custom_reg.sets_containing(MTOR_M, allowed_layers=("open_core",))}
    assert "CPX-503" in open_sets_h and "CPX-503" in open_sets_m
    for blocked in ("FAKE_SET:SA_COMPLEX", "FAKE_SET:OPEN_SET_SA_EDGE", "FAKE_SET:SA_SET_OPEN_EDGE"):
        assert blocked not in open_sets_h and blocked not in open_sets_m
    sa_sets_h = {s["set_id"] for s in custom_reg.sets_containing(MTOR_H, allowed_layers=("open_core", "share_alike"))}
    assert {"FAKE_SET:SA_COMPLEX", "FAKE_SET:OPEN_SET_SA_EDGE", "FAKE_SET:SA_SET_OPEN_EDGE"} <= sa_sets_h

    # 2. GO true-path propagation respects strictest layer along path
    go_root_open = {m["gene_id"]: m for m in custom_reg.members_of("GO:0008150", allowed_layers=("open_core",))}
    assert MTOR_H in go_root_open and go_root_open[MTOR_H]["member_role"] == "transitive_annotated_gene"
    assert MLST8_H not in go_root_open  # blocked by share_alike intermediate GO:9990010
    go_root_all = {m["gene_id"]: m for m in custom_reg.members_of("GO:0008150", allowed_layers=None)}
    assert MLST8_H in go_root_all and go_root_all[MLST8_H]["licence_layer"] == "share_alike"

    # Strictest layer is kept across both set_layer and member_layer when propagating GO seeds upward
    sc_prop = {
        (r["set_id"], r["source"]): r
        for r in custom_reg.sets_containing("ENSG00000999002", allowed_layers=None)
    }
    assert sc_prop[("GO:0008150", "goa_sa_set")]["licence_layer"] == "share_alike"
    assert sc_prop[("GO:0008150", "goa_sa_edge")]["licence_layer"] == "share_alike"

    # 3. parents_of / children_of allowed_layers filtering
    assert custom_reg.parents_of("FPLX:mTORC1", allowed_layers=("open_core",)) == []
    assert [p["id"] for p in custom_reg.parents_of("FPLX:mTORC1", allowed_layers=("open_core", "share_alike"))] == [
        "FAKE_SET:SA_COMPLEX"
    ]
    assert "FAKE_SET:SA_COMPLEX" not in {
        c["id"] for c in custom_reg.children_of("GO:0008150", allowed_layers=("open_core",))
    }
    assert "FAKE_SET:SA_COMPLEX" in {
        c["id"] for c in custom_reg.children_of("GO:0008150", allowed_layers=("open_core", "share_alike"))
    }

    # 4. equivalents_of: unknown root, reverse edges, transitive flag, root & neighbour layer guards
    assert custom_reg.equivalents_of("FAKE_SET:DOES_NOT_EXIST") == []
    assert custom_reg.equivalents_of("FAKE_SET:SA_COMPLEX", allowed_layers=("open_core",)) == []
    assert any(e["id"] == "FPLX:mTORC1" for e in custom_reg.equivalents_of("FAKE_SET:SA_COMPLEX", allowed_layers=("open_core", "share_alike")))
    assert "FAKE_SET:SA_COMPLEX" not in {e["id"] for e in custom_reg.equivalents_of("FPLX:mTORC1", allowed_layers=("open_core",))}

    eq_open = {e["id"]: e["distance"] for e in custom_reg.equivalents_of("FAKE_SET:EQ_CHAIN_A", allowed_layers=("open_core",))}
    assert eq_open == {"FAKE_SET:EQ_CHAIN_B": 1, "FAKE_SET:EQ_CHAIN_C": 2}
    eq_direct = {e["id"] for e in custom_reg.equivalents_of("FAKE_SET:EQ_CHAIN_A", transitive=False, allowed_layers=("open_core",))}
    assert eq_direct == {"FAKE_SET:EQ_CHAIN_B"}
    assert {e["id"]: e["distance"] for e in custom_reg.equivalents_of("FAKE_SET:EQ_CHAIN_C", allowed_layers=("open_core",))} == {
        "FAKE_SET:EQ_CHAIN_B": 1,
        "FAKE_SET:EQ_CHAIN_A": 2,
    }
    eq_all = {e["id"] for e in custom_reg.equivalents_of("FAKE_SET:EQ_CHAIN_A", allowed_layers=("open_core", "share_alike"))}
    assert {"FAKE_SET:EQ_SA_BRIDGE", "FAKE_SET:EQ_BEHIND_SA"} <= eq_all

    # include_annotations=True also enforces allowed_layers on go_annotation targets
    ann_open = {
        e["id"]
        for e in custom_reg.equivalents_of(
            "FAKE_SET:OPEN_WITH_SA_GO_ANN", include_annotations=True, allowed_layers=("open_core",)
        )
    }
    assert "GO:9990010" not in ann_open
    ann_sa = {
        e["id"]
        for e in custom_reg.equivalents_of(
            "FAKE_SET:OPEN_WITH_SA_GO_ANN", include_annotations=True, allowed_layers=("open_core", "share_alike")
        )
    }
    assert "GO:9990010" in ann_sa

    # 5. compile_set_evidence: role priority, equivalent_set_ids layer guard
    obs = pd.DataFrame([_obs_row("FAKE_CONTRAST_LAYER", MTOR_H, 1.1, 0.2, 1e-3, 1e-2)])
    cpx_rollup = compile_set_evidence("CPX-503", obs, reg=custom_reg)
    assert cpx_rollup["by_contrast"][0]["measured_members"][0]["member_role"] == "subunit"

    go_rollup = compile_set_evidence("GO:0008150", obs, reg=custom_reg)
    assert go_rollup["by_contrast"][0]["measured_members"][0]["member_role"] == "transitive_annotated_gene"

    fplx_open_rollup = compile_set_evidence("FPLX:mTORC1", obs, reg=custom_reg, allowed_layers=("open_core",))
    assert fplx_open_rollup["equivalent_set_ids"] == ["GO:0031931"]
    fplx_sa_rollup = compile_set_evidence("FPLX:mTORC1", obs, reg=custom_reg, allowed_layers=("open_core", "share_alike"))
    assert set(fplx_sa_rollup["equivalent_set_ids"]) == {"FAKE_SET:SA_COMPLEX", "GO:0031931"}

    with pytest.raises(PermissionError, match="share_alike"):
        compile_set_evidence("FAKE_SET:SA_COMPLEX", obs, reg=custom_reg, allowed_layers=("open_core",))
    ok = compile_set_evidence("FAKE_SET:SA_COMPLEX", obs, reg=custom_reg, allowed_layers=("open_core", "share_alike"))
    assert ok["n_total_members"] == 1 and ok["by_contrast"][0]["n_measured_members"] == 1

    open_set_sa_blocked = compile_set_evidence("FAKE_SET:OPEN_SET_SA_EDGE", obs, reg=custom_reg, allowed_layers=("open_core",))
    assert open_set_sa_blocked["n_total_members"] == 0 and open_set_sa_blocked["by_contrast"] == []
    open_set_sa_ok = compile_set_evidence("FAKE_SET:OPEN_SET_SA_EDGE", obs, reg=custom_reg, allowed_layers=("open_core", "share_alike"))
    assert open_set_sa_ok["n_total_members"] == 1 and open_set_sa_ok["by_contrast"][0]["n_measured_members"] == 1

    # Cell lines with a taxon must not trigger cross_taxon_hits
    assert custom_reg.cross_taxon_hits(["CELL_ONLY_TIME", "AAA_FAKE:COLLIDE_CELL"], MOUSE) == {
        "id_hits": [],
        "other_taxon_names": [],
    }

    # 6. Lookup tier & species grouping guards (kills r3_* lookup mutants)
    assert custom_reg.lookup("MTOR", taxon=HUMAN, limit=1)[0]["id"] == MTOR_H
    assert custom_reg.lookup("MTOR", limit=1)[0]["id"] == MTOR_H
    assert custom_reg.lookup("MTOR", limit=5)[0]["id"] == MTOR_H
    no_tax_mtor = custom_reg.lookup("MTOR", limit=10)
    mtor_ids = [h["id"] for h in no_tax_mtor]
    assert mtor_ids.index(MTOR_H) < mtor_ids.index("FAKE_SET:EQ_CHAIN_A") < mtor_ids.index("AAA_FAKE:COLLIDE_CELL")
    # Existing ontology term beats set term at the same (rank, length)
    assert custom_reg.lookup("test disease", limit=1)[0]["id"] == "MONDO:0000001"
    # Unfiltered pool keeps sets and genes ranked cleanly by tier even at limit=1
    assert custom_reg.lookup("test disease", taxon=HUMAN, limit=1)[0]["id"] == "MONDO:0000001"


def test_loader_refuses_invalid_xrefs_go_annotations_and_unknown_members(mini_built: Path, tmp_path: Path) -> None:
    # N1: xrefs and go_annotations naming a gene, dangling ID, or self-ID must fail loudly at load
    for bad_label, extra_set in (
        ("gene", {"id": "FAKE_SET:BAD_GENE_XREF", "type": "complex", "name": "Bad gene xref",
                  "source": "fake 1.0", "licence": "CC0 1.0", "licence_layer": "open_core", "synonyms": [], "xrefs": [MTOR_H]}),
        ("dangling", {"id": "FAKE_SET:BAD_DANGLING", "type": "complex", "name": "Bad dangling xref",
                      "source": "fake 1.0", "licence": "CC0 1.0", "licence_layer": "open_core", "synonyms": [], "xrefs": ["FAKE_SET:NOPE"]}),
        ("self", {"id": "FAKE_SET:BAD_SELF", "type": "complex", "name": "Bad self xref",
                  "source": "fake 1.0", "licence": "CC0 1.0", "licence_layer": "open_core", "synonyms": [], "xrefs": ["FAKE_SET:BAD_SELF"]}),
        ("goann_gene", {"id": "FAKE_SET:BAD_GOANN_GENE", "type": "complex", "name": "Bad goann gene",
                        "source": "fake 1.0", "licence": "CC0 1.0", "licence_layer": "open_core", "synonyms": [], "go_annotations": [MTOR_H]}),
        ("goann_dangling", {"id": "FAKE_SET:BAD_GOANN_DANGLING", "type": "complex", "name": "Bad goann dangling",
                            "source": "fake 1.0", "licence": "CC0 1.0", "licence_layer": "open_core", "synonyms": [], "go_annotations": ["GO:9999999"]}),
    ):
        bad_dir = _tamper_mini(mini_built, tmp_path / f"xref_{bad_label}", extra_sets=[extra_set])
        with pytest.raises(RuntimeError):
            Registry.load(REPO_ROOT, data_dir=bad_dir)

    # N2: member row naming missing gene, existing non-gene term, or unknown licence_layer must fail loudly at load
    bad_mem_dir = _tamper_mini(
        mini_built,
        tmp_path / "bad_member_gene",
        extra_members=["CPX-503\tENSG00009999999\tsubunit\t1\tfake\t1.0\tCC0 1.0\topen_core"],
    )
    with pytest.raises(RuntimeError, match="unknown set or non-gene"):
        Registry.load(REPO_ROOT, data_dir=bad_mem_dir)

    bad_mem_type_dir = _tamper_mini(
        mini_built,
        tmp_path / "bad_member_nongene",
        extra_members=["CPX-503\tMONDO:0000001\tsubunit\t1\tfake\t1.0\tCC0 1.0\topen_core"],
    )
    with pytest.raises(RuntimeError, match="unknown set or non-gene"):
        Registry.load(REPO_ROOT, data_dir=bad_mem_type_dir)

    bad_mem_layer_dir = _tamper_mini(
        mini_built,
        tmp_path / "bad_member_layer",
        extra_members=[f"CPX-503\t{MTOR_H}\tsubunit\t1\tfake\t1.0\tCC BY-SA\tunknown_layer"],
    )
    with pytest.raises(RuntimeError, match="unknown licence_layer"):
        Registry.load(REPO_ROOT, data_dir=bad_mem_layer_dir)

    # Empty set and duplicated member row roll up safely
    dup_dir = _tamper_mini(
        mini_built,
        tmp_path / "dup_and_empty",
        extra_sets=[
            {"id": "FAKE_SET:EMPTY", "type": "complex", "name": "Empty", "source": "fake 1.0",
             "licence": "CC0 1.0", "licence_layer": "open_core", "synonyms": []},
            {"id": "FAKE_SET:DUP", "type": "complex", "name": "Dup", "source": "fake 1.0",
             "licence": "CC0 1.0", "licence_layer": "open_core", "synonyms": []},
        ],
        extra_members=[f"FAKE_SET:DUP\t{MTOR_H}\tsubunit\t1\tfake\t1.0\tCC0 1.0\topen_core"] * 2,
    )
    dup_reg = Registry.load(REPO_ROOT, data_dir=dup_dir)
    obs = pd.DataFrame([_obs_row("FAKE_C_DUP", MTOR_H, 0.5, 0.1, 1e-3, 1e-2)])
    empty_roll = compile_set_evidence("FAKE_SET:EMPTY", obs, reg=dup_reg)
    assert empty_roll["n_total_members"] == 0 and empty_roll["by_contrast"] == []
    assert len(dup_reg.members_of("FAKE_SET:DUP")) == 1
    dup_roll = compile_set_evidence("FAKE_SET:DUP", obs, reg=dup_reg)
    assert dup_roll["n_total_members"] == 1 and dup_roll["by_contrast"][0]["n_measured_members"] == 1


def test_compile_map_drops_set_link_columns_from_entities(mini_built: Path, tmp_path: Path) -> None:
    mini_reg = Registry.load(REPO_ROOT, data_dir=mini_built)
    root = tmp_path / "repo"
    (root / "papers").mkdir(parents=True)
    (root / "datasets").mkdir(parents=True)
    (root / "registry").mkdir(parents=True)
    (root / "registry" / "seed_terms.yaml").symlink_to(REPO_ROOT / "registry" / "seed_terms.yaml")
    (root / "schema").symlink_to(REPO_ROOT / "schema", target_is_directory=True)
    db_out = tmp_path / "compiled.sqlite"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("a4b.compiler.Registry.load", classmethod(lambda cls, *a, **kw: mini_reg))
        compile_map(tmp_path / "no_entries", db_out, repo_root=root)
    conn = sqlite3.connect(db_out)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(entities)")}
    finally:
        conn.close()
    assert "synonyms" not in cols
    assert "xrefs" not in cols
    assert "go_annotations" not in cols


@pytest.mark.parametrize(
    "tampered",
    ["registry_v1_sets.jsonl.gz", "registry_v1_set_members.tsv.gz", "registry_v1_parents.tsv.gz"],
)
def test_loader_refuses_tampered_or_symlinked_set_files(mini_built: Path, tmp_path: Path, tampered: str) -> None:
    sym_dir = tmp_path / "sym"
    shutil.copytree(mini_built, sym_dir, ignore=shutil.ignore_patterns("build", "registry_v1_taxonomy.jsonl.gz"))
    (sym_dir / tampered).unlink()
    (sym_dir / tampered).symlink_to(mini_built / tampered)
    with pytest.raises(RuntimeError, match="symlink"):
        Registry.load(REPO_ROOT, data_dir=sym_dir)

    bad_dir = tmp_path / "bad"
    shutil.copytree(mini_built, bad_dir, ignore=shutil.ignore_patterns("build", "registry_v1_taxonomy.jsonl.gz"))
    with gzip.open(bad_dir / tampered, "wt", encoding="utf-8") as f:
        f.write("corrupted\n")
    with pytest.raises(RuntimeError, match="does not match the sha256"):
        Registry.load(REPO_ROOT, data_dir=bad_dir)


def test_loader_refuses_mismatched_set_members_relation_count(mini_built: Path, tmp_path: Path) -> None:
    bad_cnt = tmp_path / "bad_cnt"
    shutil.copytree(mini_built, bad_cnt, ignore=shutil.ignore_patterns("build", "registry_v1_taxonomy.jsonl.gz"))
    manifest_path = bad_cnt / "registry_v1_sources.yaml"
    m = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    m["set_members"]["relations"] += 5
    manifest_path.write_text(yaml.safe_dump(m, sort_keys=False), encoding="utf-8")
    with pytest.raises(RuntimeError, match="relations, the manifest says"):
        Registry.load(REPO_ROOT, data_dir=bad_cnt)


@pytest.fixture(scope="module")
def mini_built_inputs(tmp_path_factory):
    import importlib.util
    import zipfile

    tmp_path = tmp_path_factory.mktemp("kan117_mini_inputs")

    spec = importlib.util.spec_from_file_location("build_registry_v1", REPO_ROOT / "scripts" / "build_registry_v1.py")
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)

    sources = tmp_path / "sources"
    raw = sources / "raw"
    raw.mkdir(parents=True)

    def gz(rel: str, lines: list[str]) -> None:
        p = raw / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(p, "wt", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    def plain(rel: str, lines: list[str]) -> None:
        p = raw / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    ens = "https://ftp.example.org"
    cfg = {
        "ortholog_reference": "human",
        "taxonomy": {"url": f"{ens}/taxdmp_2026-12-01.zip"},
        "species": [
            {
                "key": "human",
                "taxon": HUMAN,
                "scientific_name": "Homo sapiens",
                "ensembl_name": "homo_sapiens",
                "core": True,
                "assembly": "GRCh38",
                "release": "Ensembl 116",
                "provider": "ensembl",
                "gtf": f"{ens}/Homo_sapiens.GRCh38.116.gtf.gz",
                "uniprot": f"{ens}/Homo_sapiens.GRCh38.116.uniprot.tsv.gz",
                "ncbi_gene_info": f"{ens}/Homo_sapiens.gene_info.gz",
                "ncbi_id_from": ["Ensembl"],
                "ncbi_nomenclature_xrefs": ["HGNC"],
                "orthologs": {"urls": [f"{ens}/homologies/homo_sapiens/Compara.116.protein_default.homologies.tsv.gz"]},
            },
            {
                "key": "mouse",
                "taxon": MOUSE,
                "scientific_name": "Mus musculus",
                "ensembl_name": "mus_musculus",
                "core": True,
                "assembly": "GRCm39",
                "release": "Ensembl 116",
                "provider": "ensembl",
                "gtf": f"{ens}/Mus_musculus.GRCm39.116.gtf.gz",
                "orthologs": {
                    "file": "registry_v1_orthologs.tsv.gz",
                    "urls": [f"{ens}/homologies/mus_musculus/Compara.116.protein_default.homologies.tsv.gz"],
                },
            },
        ],
        "set_sources": {
            "famplex": {
                "release": "0.0.5",
                "licence": "CC0 1.0",
                "licence_layer": "open_core",
                "licence_url": f"{ens}/famplex/LICENSE.txt",
                "licence_checked": "2026-12-03",
                "licence_quote": "CC0 1.0 Universal",
                "subdir": "famplex/0.0.5",
                "files": {
                    "famplex_entities": f"{ens}/famplex/entities.csv",
                    "famplex_relations": f"{ens}/famplex/relations.csv",
                    "famplex_equivalences": f"{ens}/famplex/equivalences.csv",
                    "famplex_grounding": f"{ens}/famplex/grounding_map.csv",
                },
            },
            "complex_portal": {
                "url": f"{ens}/complex_portal/9606.tsv",
                "subdir": "complex_portal",
                "release": "2026-11-20",
                "licence": "CC0 1.0",
                "licence_layer": "open_core",
                "licence_url": f"{ens}/complex_portal/license.md",
                "licence_checked": "2026-12-03",
                "licence_quote": "Creative Commons Public Domain (CC0) License",
            },
            "go": {
                "url": f"{ens}/go-basic.obo",
                "release": "releases/2026-07-26",
                "licence": "CC BY 4.0",
                "licence_layer": "open_core",
                "licence_url": "obo header terms:license",
                "licence_checked": "2026-12-03",
                "licence_quote": "http://creativecommons.org/licenses/by/4.0/",
            },
            "goa": {
                "key": "goa_human",
                "url": f"{ens}/goa_human.gaf.gz",
                "release": "2026-05-21",
                "licence": "CC BY 4.0",
                "licence_layer": "open_core",
                "licence_url": f"{ens}/go-citation-policy",
                "licence_checked": "2026-12-03",
                "licence_quote": "Creative Commons Attribution 4.0 License",
            },
            "reactome": {
                "release": "98",
                "licence": "CC0 1.0",
                "licence_layer": "open_core",
                "licence_url": f"{ens}/reactome/license",
                "licence_checked": "2026-12-03",
                "licence_quote": "Creative Commons Public Domain Dedication (CC0)",
                "subdir": "reactome/98",
                "pathway_prefix": "R-HSA-",
                "files": {
                    "reactome_pathways": f"{ens}/reactome/ReactomePathways.txt",
                    "reactome_relations": f"{ens}/reactome/ReactomePathwaysRelation.txt",
                    "reactome_gmt": f"{ens}/reactome/ReactomePathways.gmt.zip",
                },
            },
            "cellosaurus": {
                "url": f"{ens}/cellosaurus.obo",
                "release": "57.0",
                "licence": "CC BY 4.0",
                "licence_layer": "open_core",
                "licence_url": f"{ens}/cellosaurus/README",
                "licence_checked": "2026-12-03",
                "licence_quote": "Creative Commons Attribution 4.0 International (CC BY 4.0)",
            },
        },
    }

    fake_m2 = "ENSMUSG00000999999"
    rptor_para = "ENSG00000999001"
    shared_sym_2 = "ENSG00000999002"
    nonref_gene = "ENSG00000999003"
    gz(
        "Homo_sapiens.GRCh38.116.gtf.gz",
        [
            f'1\tens\tgene\t1\t10\t.\t+\t.\tgene_id "{MTOR_H}"; gene_name "MTOR"; gene_biotype "protein_coding";',
            f'1\tens\tgene\t20\t30\t.\t+\t.\tgene_id "{RPTOR_H}"; gene_name "RPTOR"; gene_biotype "protein_coding";',
            f'1\tens\tgene\t40\t50\t.\t+\t.\tgene_id "{MLST8_H}"; gene_name "MLST8"; gene_biotype "protein_coding";',
            f'1\tens\tgene\t60\t70\t.\t+\t.\tgene_id "{rptor_para}"; gene_name "RPTOR_P"; gene_biotype "protein_coding";',
            f'1\tens\tgene\t80\t90\t.\t+\t.\tgene_id "{shared_sym_2}"; gene_name "DUPSYM"; gene_biotype "protein_coding";',
        ],
    )
    gz(
        "Homo_sapiens.GRCh38.116.uniprot.tsv.gz",
        [
            "gene_stable_id\ttranscript_stable_id\tprotein_stable_id\txref\tdb_name\tinfo_type\txref_identity\tensembl_identity\tlinkage_type",
            f"{MTOR_H}\tT1\tP1\tP42345\tUniprot/SWISSPROT\tDIRECT\t100\t100\t-",
            f"{RPTOR_H}\tT2\tP2\tQ8N122\tUniprot/SWISSPROT\tDIRECT\t100\t100\t-",
            f"{rptor_para}\tT3\tP3\tQ8N122\tUniprot/SWISSPROT\tDIRECT\t100\t100\t-",
            f"{nonref_gene}\tT4\tP4\tP42345\tUniprot/SWISSPROT\tDIRECT\t100\t100\t-",
        ],
    )
    gz(
        "Homo_sapiens.gene_info.gz",
        [
            "#tax_id\tGeneID\tSymbol\tLocusTag\tSynonyms\tdbXrefs\tchromosome\tmap_location\tdescription\ttype_of_gene\tSymbol_from_nomenclature_authority\tFull_name_from_nomenclature_authority\tNomenclature_status\tOther_designations\tModification_date\tFeature_type",
            f"9606\t2475\tMTOR\t-\tFRAP1|DUPSYM\tEnsembl:{MTOR_H}|HGNC:HGNC:3942\t1\t1p36\tmTOR\tprotein-coding\tMTOR\tmechanistic target of rapamycin kinase\tO\t-\t20260101\t-",
            f"9606\t57521\tRPTOR\t-\tRaptor|SHARED_SYN\tEnsembl:{RPTOR_H}|HGNC:HGNC:30287\t17\t17q25\traptor\tprotein-coding\tRPTOR\traptor complex 1 subunit\tO\t-\t20260101\t-",
            f"9606\t64223\tMLST8\t-\tGbetaL|SHARED_SYN\tEnsembl:{MLST8_H}|HGNC:HGNC:24825\t16\t16p13\tMLST8\tprotein-coding\tMLST8\tLST8 kinase subunit homolog\tO\t-\t20260101\t-",
            f"9606\t99902\tDUPSYM\t-\t-\tEnsembl:{shared_sym_2}|HGNC:HGNC:99902\t1\t1p36\tdup\tprotein-coding\tDUPSYM\tdup sym\tO\t-\t20260101\t-",
        ],
    )
    gz(
        "Mus_musculus.GRCm39.116.gtf.gz",
        [
            f'1\tens\tgene\t1\t10\t.\t+\t.\tgene_id "{MTOR_M}"; gene_name "Mtor"; gene_biotype "protein_coding";',
            f'1\tens\tgene\t20\t30\t.\t+\t.\tgene_id "{fake_m2}"; gene_name "FakeM2"; gene_biotype "protein_coding";',
        ],
    )
    compara_hdr = (
        "gene_stable_id\tprotein_stable_id\tspecies\tidentity\thomology_type\thomology_gene_stable_id\t"
        "homology_protein_stable_id\thomology_species\thomology_identity\tdn\tds\tgoc_score\twga_coverage\t"
        "is_high_confidence\thomology_id"
    )
    compara_rows = [
        compara_hdr,
        f"{MTOR_M}\tMP1\tmus_musculus\t99\tortholog_one2one\t{MTOR_H}\tHP1\thomo_sapiens\t99\tNULL\tNULL\t100\t100.0\t1\t1",
        f"{fake_m2}\tMP2\tmus_musculus\t60\tortholog_one2many\t{RPTOR_H}\tHP2\thomo_sapiens\t60\tNULL\tNULL\t50\t50.0\t0\t2",
        f"{fake_m2}\tMP2\tmus_musculus\t90\tortholog_one2many\t{MTOR_H}\tHP1\thomo_sapiens\t90\tNULL\tNULL\t100\t100.0\t1\t3",
    ]
    gz("compara/homo_sapiens/Compara.116.protein_default.homologies.tsv.gz", compara_rows)
    gz("compara/mus_musculus/Compara.116.protein_default.homologies.tsv.gz", compara_rows)

    with zipfile.ZipFile(raw / "taxdmp_2026-12-01.zip", "w") as z:
        z.writestr("nodes.dmp", "9606\t|\t1\t|\tspecies\t|\n10090\t|\t1\t|\tspecies\t|\n")
        z.writestr(
            "names.dmp",
            "9606\t|\tHomo sapiens\t|\t\t|\tscientific name\t|\n"
            "10090\t|\tMus musculus\t|\t\t|\tscientific name\t|\n",
        )

    obo = "format-version: 1.2\ndata-version: test\n\n[Term]\nid: {id}\nname: {name}\n{extra}\n"
    for fname, (tid, lbl, extra) in {
        "uberon-basic.obo": ("UBERON:0000001", "test organ", ""),
        "po.obo": ("PO:0025131", "plant anatomical entity", ""),
        "wbbt.obo": ("WBbt:0005745", "pseudocoelom", ""),
        "cl-basic.obo": ("CL:0000001", "test cell", ""),
        "mondo.obo": ("MONDO:0000001", "test disease", ""),
        "mp.obo": ("MP:0000001", "test phenotype", ""),
        "obi.obo": ("OBI:0000001", "test assay", "is_a: OBI:0000070"),
        "efo.obo": ("EFO:0000001", "test efo assay", "is_a: OBI:0000070"),
    }.items():
        plain(fname, [obo.format(id=tid, name=lbl, extra=extra)])
    gz(
        "chebi.obo.gz",
        [
            obo.format(id="CHEBI:1", name="test chemical", extra="subset: 3:STAR"),
            "[Term]\nid: CHEBI:5298\nname: genipin\nsubset: 2:STAR\n",
            "[Term]\nid: CHEBI:95010\nname: VER155008\nsubset: 2:STAR\n",
        ],
    )

    plain("famplex/0.0.5/entities.csv", ["mTORC1", "MISSING_FAM"])
    plain(
        "famplex/0.0.5/relations.csv",
        [
            "HGNC,MTOR,partof,FPLX,mTORC1",
            "HGNC,RPTOR,partof,FPLX,mTORC1",
            "HGNC,NO_SUCH_SYMBOL,isa,FPLX,MISSING_FAM",
        ],
    )
    plain("famplex/0.0.5/equivalences.csv", ["GO,GO:0031931,mTORC1", "GO,GO:0000999,UNKNOWN_FPLX"])
    plain("famplex/0.0.5/grounding_map.csv", ["mTORC1,FPLX,mTORC1,,,,"])

    plain(
        "complex_portal/9606.tsv",
        [
            "#Complex ac\tRecommended name\tAliases for complex\tTaxonomy identifier\tIdentifiers (and stoichiometry) of molecules in complex\tEvidence Code\tExperimental evidence\tGo Annotations\tCross references\tDescription\tComplex properties\tComplex assembly\tLigand\tDisease\tAgonist\tAntagonist\tComment\tSource\tExpanded participant list",
            "CPX-503\tmTORC1 complex\tMammalian TORC1\t9606\tP42345(2)|[Q8N122,Q99999](2)\tECO:0000353\t-\tGO:0031931(TORC1 complex)|GO:0032008(positive regulation of TOR signaling)\t-\tdesc\tprop\tHeterodimer\t-\t-\t-\t-\t-\tintact\tP42345(2)|[Q8N122,Q99999](2)",
            "CPX-999\tOther complex\tOther\t9606\tP42345(1)\tECO:0000353\t-\tGO:0031931(TORC1 complex)\t-\tdesc\tprop\tMonomer\t-\t-\t-\t-\t-\tintact\tP42345(1)",
        ],
    )
    plain(
        "go-basic.obo",
        [
            "format-version: 1.2\ndata-version: releases/2026-07-26\nproperty_value: terms:license http://creativecommons.org/licenses/by/4.0/\n\n"
            "[Term]\nid: GO:0008150\nname: biological_process\nnamespace: biological_process\n\n"
            "[Term]\nid: GO:0032008\nname: positive regulation of TOR signaling\nnamespace: biological_process\nis_a: GO:0008150 ! biological_process\n\n"
            "[Term]\nid: GO:0032991\nname: protein-containing complex\nnamespace: cellular_component\n\n"
            "[Term]\nid: GO:0031931\nname: TORC1 complex\nnamespace: cellular_component\nis_a: GO:0032991 ! protein-containing complex\n\n"
            "[Term]\nid: GO:0099901\nname: child process\nnamespace: biological_process\nrelationship: part_of GO:0032008 ! positive regulation of TOR signaling\n"
        ],
    )
    gz(
        "goa_human.gaf.gz",
        [
            "!gaf-version: 2.2",
            "UniProtKB\tP42345\tMTOR\tpart_of\tGO:0031931\tFAKE_REF:1\tIDA\t\tC\tmTOR\tMTOR\tprotein\ttaxon:9606\t20260101\tUniProt\t\t",
            "UniProtKB\tQ8N122\tRPTOR\tpart_of\tGO:0099901\tFAKE_REF:3\tIDA\t\tP\traptor\tRPTOR\tprotein\ttaxon:9606\t20260101\tUniProt\t\t",
            "UniProtKB\tQ8N122\tRPTOR\tNOT|part_of\tGO:0031931\tFAKE_REF:2\tIDA\t\tC\traptor\tRPTOR\tprotein\ttaxon:9606\t20260101\tUniProt\t\t",
            "UniProtKB\tP42345\tMTOR\tinvolved_in\tGO:0032008\tGO_REF:1\tIEA\t\tP\tmTOR\tMTOR\tprotein\ttaxon:9606\t20260101\tUniProt\t\t",
            "UniProtKB\tP42345\tMTOR\tinvolved_in\tGO:9999999\tFAKE_REF:4\tIDA\t\tP\tmTOR\tMTOR\tprotein\ttaxon:9606\t20260101\tUniProt\t\t",
            "UniProtKB\tQ00000\tFAKE\tpart_of\tGO:0031931\tFAKE_REF:1\tIDA\t\tC\tfake\tFAKE\tprotein\ttaxon:9606\t20260101\tUniProt\t\t",
        ],
    )
    plain(
        "reactome/98/ReactomePathways.txt",
        [
            "R-HSA-166208\tmTORC1-mediated signalling\tHomo sapiens",
            "R-HSA-1\tRoot\tHomo sapiens",
            "R-MMU-166208\tmTORC1-mediated signalling\tMus musculus",
        ],
    )
    plain("reactome/98/ReactomePathwaysRelation.txt", ["R-HSA-1\tR-HSA-166208"])
    with zipfile.ZipFile(raw / "reactome/98/ReactomePathways.gmt.zip", "w") as z:
        z.writestr("ReactomePathways.gmt", "mTORC1-mediated signalling\tR-HSA-166208\tMTOR\tDUPSYM\tSHARED_SYN\tUNMAPPED_SYM\n")
    plain(
        "cellosaurus.obo",
        [
            "format-version: 1.2\ndata-version: 57.0\n\n"
            "[Term]\nid: CVCL_2119\nname: MOLM-13\nsynonym: \"MOLM13\" RELATED []\nxref: NCBI_TaxID:9606 ! Homo sapiens\n\n"
            "[Term]\nid: CVCL_HYB1\nname: Hybridoma-1\nxref: NCBI_TaxID:9606 ! Homo sapiens\nxref: NCBI_TaxID:10090 ! Mus musculus\n"
        ],
    )

    log = {
        src["key"]: {"retrieved": "2026-12-03", "bytes": 1, "sha256": builder.sha256(builder._path(sources, src))}
        for src in builder.all_sources(cfg)
    }
    (sources / "downloads.json").write_text(json.dumps(log), encoding="utf-8")
    return builder, sources, cfg


@pytest.fixture(scope="module")
def mini_built(mini_built_inputs, tmp_path_factory) -> Path:
    builder, sources, cfg = mini_built_inputs
    out = tmp_path_factory.mktemp("kan117_mini_out")
    builder.build(sources, cfg, out)
    (out / "curated_synonyms.yaml").write_text(
        yaml.safe_dump({"schema_version": "0.1", "synonyms": []}), encoding="utf-8"
    )
    return out


def test_builder_parses_set_sources_and_records_unmapped_member_exclusions(mini_built: Path) -> None:
    out = mini_built
    built_manifest = yaml.safe_load((out / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    excl_keys = set(built_manifest["exclusions"])
    assert any(k.startswith("famplex_relations:") for k in excl_keys), excl_keys
    assert any(k.startswith("famplex_equivalences:") for k in excl_keys), excl_keys
    assert any(k.startswith("complex_portal:") for k in excl_keys), excl_keys
    assert any(k.startswith("goa_human:") for k in excl_keys), excl_keys
    assert any(k.startswith("reactome_gmt:") for k in excl_keys), excl_keys
    assert "goa_human: GO term obsolete or absent from kept BP/CC subset" in excl_keys
    assert "reactome_gmt: ambiguous gene synonym shared by multiple reference genes" in excl_keys
    assert "ensembl_uniprot_human: gene not in Ensembl 116 GTF" in excl_keys

    with gzip.open(out / "registry_v1_exclusions.tsv.gz", "rt", encoding="utf-8") as f:
        excl_text = f.read()
    assert "ENSG00000999003" in excl_text
    assert "UNKNOWN_FPLX" in excl_text
    assert "GO:9999999" in excl_text

    built_reg = Registry.load(REPO_ROOT, data_dir=out)
    assert built_reg.get("CVCL_2119")["taxon"] == HUMAN
    assert built_reg.get("CVCL_HYB1") is not None and built_reg.get("CVCL_HYB1").get("taxon") is None
    assert built_reg.get("FPLX:mTORC1")["type"] == "complex"
    assert built_reg.get("FPLX:MISSING_FAM")["type"] == "protein_family"
    assert built_reg.get("R-MMU-166208") is None

    # Multi-gene shared UniProt accession expands to all reference genes with paralog_subunit role
    cpx_roles = {m["gene_id"]: m["member_role"] for m in built_reg.members_of("CPX-503")}
    assert cpx_roles == {
        MTOR_H: "subunit",
        RPTOR_H: "paralog_subunit",
        "ENSG00000999001": "paralog_subunit",
    }
    # NOT and IEA rows excluded; IDA row kept; shared UniProt Q8N122 expands to both reference genes
    assert {m["gene_id"] for m in built_reg.members_of("GO:0031931")} == {MTOR_H}
    go999_mems = {m["gene_id"] for m in built_reg.members_of("GO:0099901")}
    assert go999_mems == {RPTOR_H, "ENSG00000999001"}
    # part_of propagation from GO:0099901 -> GO:0032008 -> GO:0008150
    assert {m["gene_id"] for m in built_reg.members_of("GO:0032008")} == {RPTOR_H, "ENSG00000999001"}
    assert {m["gene_id"] for m in built_reg.members_of("GO:0008150")} == {RPTOR_H, "ENSG00000999001"}
    assert "GO:0032008" in {s["set_id"] for s in built_reg.sets_containing(RPTOR_H)}
    assert "GO:0008150" in {s["set_id"] for s in built_reg.sets_containing("ENSG00000999001")}

    # Shared symbol DUPSYM expands to both reference genes; ambiguous SHARED_SYN is excluded
    assert {m["gene_id"] for m in built_reg.members_of("R-HSA-166208")} == {MTOR_H, "ENSG00000999002"}
    assert any(p["id"] == "GO:0008150" for p in built_reg.parents_of("GO:0032008"))
    assert any(p["id"] == "R-HSA-1" for p in built_reg.parents_of("R-HSA-166208"))

    # B1: Complex Portal GO annotations link ONLY to GO complex terms, not BP terms, and never chain complexes
    assert {e["id"] for e in built_reg.equivalents_of("FPLX:mTORC1")} == {"GO:0031931"}
    assert built_reg.equivalents_of("CPX-503") == []
    assert built_reg.equivalents_of("CPX-999") == []
    cpx_ann = {e["id"] for e in built_reg.equivalents_of("CPX-503", include_annotations=True)}
    assert "GO:0031931" in cpx_ann
    assert "GO:0032008" not in cpx_ann

    # High-confidence ortholog wins when a non-human gene has multiple orthologs in the same (set_id, source)
    m2_sets = {s["set_id"]: s for s in built_reg.sets_containing("ENSMUSG00000999999")}
    assert m2_sets["CPX-503"]["is_high_confidence"] is True
    assert m2_sets["CPX-503"]["human_gene_id"] == MTOR_H

    gene_hits = built_reg.lookup("MTOR", limit=1, kind="gene")
    assert gene_hits.notices and "Weaker matches" not in gene_hits.notices[0]


def test_builder_refuses_duplicate_ids_and_unknown_member_rows(
    mini_built_inputs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builder, sources, cfg = mini_built_inputs

    orig_cell = builder.parse_cellosaurus
    monkeypatch.setattr(
        builder,
        "parse_cellosaurus",
        lambda *a, **kw: [
            *orig_cell(*a, **kw),
            {
                "id": "CPX-503",
                "type": "cell_line",
                "name": "Duplicate ID",
                "source": "cellosaurus 57.0",
                "licence": "CC BY 4.0",
                "licence_layer": "open_core",
                "synonyms": [],
            },
        ],
    )
    out_dup = tmp_path / "out_dup"
    out_dup.mkdir()
    with pytest.raises(RuntimeError, match="IDs appear in more than one source"):
        builder.build(sources, cfg, out_dup)

    monkeypatch.setattr(builder, "parse_cellosaurus", orig_cell)
    orig_cp = builder.parse_complex_portal

    def bad_cp(*a, **kw):
        t, m, eq = orig_cp(*a, **kw)
        return t, [*m, ["NO_SUCH_SET", MTOR_H, "subunit", "1", "complex_portal", "2026-11-20", "CC0 1.0", "open_core"]], eq

    monkeypatch.setattr(builder, "parse_complex_portal", bad_cp)
    out_bad = tmp_path / "out_bad"
    out_bad.mkdir()
    with pytest.raises(RuntimeError, match="set_member rows name an unknown set or non-reference gene"):
        builder.build(sources, cfg, out_bad)

    bad_cfg = yaml.safe_load(yaml.safe_dump(cfg))
    bad_cfg["set_sources"]["famplex"]["licence_layer"] = "restricted"
    bad_cfg_path = tmp_path / "bad_species.yaml"
    bad_cfg_path.write_text(yaml.safe_dump(bad_cfg), encoding="utf-8")
    with pytest.raises(ValueError, match="disallowed licence_layer"):
        builder.load_species(bad_cfg_path)


def test_famplex_and_cell_line_ids_pass_node_and_feed_grammar() -> None:
    assert feeds.validate_entity_curie("FPLX:mTORC1") == "FPLX:mTORC1"
    assert feeds.validate_entity_curie("FPLX:ETC_complex_III") == "FPLX:ETC_complex_III"
    assert is_valid_node_id("FPLX:mTORC1")
    assert is_valid_node_id("FPLX:AKT")
    assert is_valid_node_id("complex:FPLX:mTORC1")
    assert is_valid_node_id("protein:FPLX:AKT")
    assert not is_valid_node_id("FPLX:")
    assert not is_valid_node_id("FPLX:bad id")
    assert not is_valid_node_id("gene_set:FPLX:bad id")
    with pytest.raises(feeds.InvalidFeedIdError):
        feeds.validate_entity_curie("FPLX:")
