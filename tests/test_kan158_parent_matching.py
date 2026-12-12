"""KAN-158: ontology term parent storage, cycle-safe ancestor lookup, and graded parent_match in disease views."""

from __future__ import annotations

import copy
import gzip
import importlib.util
import json
from pathlib import Path
import re
import sqlite3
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

from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.disease_view import (  # noqa: E402
    DISEASE_CONTEXT_GRADE,
    DISEASE_CONTEXT_LINK_TYPE,
    DISEASE_MATCH,
    DISEASE_MATCH_ALIAS,
    DISEASE_MATCH_PARENT,
    disease_view,
    render_disease_view,
)
from a4b.imports import SCHEMAS, build_open_targets_tables  # noqa: E402
from a4b.registry import INDEX_FORMAT, Registry, compute_v1_index_plan, verify_index_file  # noqa: E402
from a4b.site import SCHEMA_FILE, build_site, export_site_data, render_disease_page  # noqa: E402
from conftest import write_gz, write_paper_entry  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    SYNTH_DISEASE,
    SYNTH_DISEASE_ALT,
    SYNTH_DISEASE_NAME,
    SYNTH_DISEASE_RAW,
    SYNTH_GENE_B,
    SYNTH_MOUSE_B,
    SYNTH_MOUSE_OBJ,
    stage_synth_kan129_papers,
    with_synth_ot_registry,
)

spec = importlib.util.spec_from_file_location("kan158_build_registry_v1", REPO_ROOT / "scripts" / "build_registry_v1.py")
builder = importlib.util.module_from_spec(spec)
sys.modules["kan158_build_registry_v1"] = builder
assert spec.loader is not None
spec.loader.exec_module(builder)

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
TSC_PARENT = "MONDO:0001734"
TSC1_CHILD = "MONDO:0008612"
PKD_UNRELATED = "MONDO:0004691"
TSC1_HUMAN = "ENSG00000165699"
TSC1_MOUSE = "ENSMUSG00000026812"
RPS6_MOUSE = "ENSMUSG00000028495"
KIDNEY = "UBERON:0002113"
PROXIMAL_TUBULE_CELL = "CL:0002306"
HEPATOCYTE = "CL:0000182"
LIVER = "UBERON:0002107"
RNA_SEQ = "OBI:0001271"
HUMAN = "NCBITaxon:9606"
MOUSE = "NCBITaxon:10090"


def _make_minimal_registry(
    tmp_path: Path,
    *,
    terms: list[dict[str, Any]],
    parent_rows: list[tuple[str, str, str]] | None = None,
    seed_relations: list[dict[str, Any]] | None = None,
    include_parents_in_manifest: bool = True,
) -> Registry:
    reg_dir = tmp_path / "registry"
    reg_dir.mkdir(parents=True, exist_ok=True)
    seed_doc = {
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "terms": [],
        "relations": seed_relations or [],
    }
    (reg_dir / "seed_terms.yaml").write_text(yaml.safe_dump(seed_doc), encoding="utf-8")
    terms_sha = write_gz(reg_dir / "registry_v1_terms.jsonl.gz", "\n".join(json.dumps(t) for t in terms) + "\n")
    taxa = [{"id": HUMAN, "name": "Homo sapiens", "synonyms": ["human"], "rank": "species", "type": "taxon"}]
    taxa_sha = write_gz(reg_dir / "registry_v1_species_taxa.jsonl.gz", json.dumps(taxa[0]) + "\n")
    orth_header = (
        "mouse_gene\thuman_gene\trelation_type\tensembl_homology_type\tmember_type\t"
        "is_high_confidence\tgoc_score\twga_coverage\n"
    )
    orth_sha = write_gz(reg_dir / "registry_v1_orthologs.tsv.gz", orth_header)
    manifest: dict[str, Any] = {
        "snapshot": {"file": "registry_v1_terms.jsonl.gz", "sha256": terms_sha},
        "orthologs": {
            "file": "registry_v1_orthologs.tsv.gz",
            "sha256": orth_sha,
            "taxon": MOUSE,
            "source": "Ensembl Compara",
            "release": "116",
            "relations": 0,
        },
        "species_taxa": {"file": "registry_v1_species_taxa.jsonl.gz", "sha256": taxa_sha},
    }
    if include_parents_in_manifest:
        rows = sorted(parent_rows or [])
        lines = ["child_id\tparent_id\trelation\n", *(f"{c}\t{p}\t{r}\n" for c, p, r in rows)]
        parents_sha = write_gz(reg_dir / "registry_v1_parents.tsv.gz", "".join(lines))
        manifest["parents"] = {
            "file": "registry_v1_parents.tsv.gz",
            "sha256": parents_sha,
            "relations": len(rows),
        }
    (reg_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    return Registry.load(repo_root=tmp_path, data_dir=reg_dir)


def test_committed_registry_stores_mondo_and_anatomy_parents(session_reg: Registry) -> None:
    direct = session_reg.parents_of(TSC1_CHILD, relations=("is_a",))
    assert any(p["id"] == TSC_PARENT and p["relation"] == "is_a" for p in direct)

    anc = session_reg.ancestors_of(TSC1_CHILD, relations=("is_a",))
    anc_ids = [a["id"] for a in anc]
    assert TSC_PARENT in anc_ids
    assert PKD_UNRELATED not in anc_ids
    tsc_entry = next(a for a in anc if a["id"] == TSC_PARENT)
    assert tsc_entry["depth"] == 1
    assert tsc_entry["relations"] == ["is_a"]

    # Seed relation CL:0000182 part_of UBERON:0002107 respects relation filtering
    hep_part_of = session_reg.parents_of(HEPATOCYTE, relations=("part_of",))
    assert any(p["id"] == LIVER and p["relation"] == "part_of" for p in hep_part_of)
    hep_is_a = session_reg.parents_of(HEPATOCYTE, relations=("is_a",))
    assert all(p["relation"] == "is_a" and p["id"] != LIVER for p in hep_is_a)

    # Real UBERON part_of edge exists in committed registry_v1_parents.tsv.gz and obeys relation filter
    row = session_reg._db.execute(
        "SELECT child_id, parent_id FROM term_parents WHERE relation = 'part_of' ORDER BY child_id LIMIT 1"
    ).fetchone()
    assert row is not None
    child_anat, parent_anat = row
    assert any(p["id"] == parent_anat and p["relation"] == "part_of" for p in session_reg.parents_of(child_anat))
    assert all(p["relation"] == "is_a" for p in session_reg.parents_of(child_anat, relations=("is_a",)))


def test_builder_extracts_is_a_across_ontologies_and_part_of_only_for_anatomy(tmp_path: Path) -> None:
    excl = builder.Exclusions()
    uberon_obo = tmp_path / "uberon.obo"
    uberon_obo.write_text(
        "format-version: 1.2\ndata-version: test-u\n\n"
        "[Term]\nid: UBERON:0000001\nname: organ\n\n"
        "[Term]\nid: UBERON:0000002\nname: cortex\n"
        "is_a: UBERON:0000001 ! organ\n"
        "relationship: part_of UBERON:0000003 ! body\n"
        "relationship: develops_from UBERON:0000004 ! bud\n"
        "is_a: UBERON:0000002 ! self loop ignored\n\n"
        "[Term]\nid: UBERON:0000003\nname: body\n"
        "relationship: BFO:0000050 UBERON:0000001 ! part of organ\n\n"
        "[Term]\nid: UBERON:0000099\nname: obsolete organ\nis_obsolete: true\nis_a: UBERON:0000001\n",
        encoding="utf-8",
    )
    _terms_u, _st_u, hdr_u = builder.parse_ontology(uberon_obo, "uberon", excl)
    assert ("UBERON:0000002", "UBERON:0000001", "is_a") in hdr_u["parents"]
    assert ("UBERON:0000002", "UBERON:0000003", "part_of") in hdr_u["parents"]
    assert ("UBERON:0000003", "UBERON:0000001", "part_of") in hdr_u["parents"]
    assert not any(c == "UBERON:0000099" or c == p for c, p, _ in hdr_u["parents"])
    assert not any(p == "UBERON:0000004" for _, p, _ in hdr_u["parents"])

    # Non-anatomy ontology (e.g. mondo, cl) keeps is_a only and ignores part_of
    mondo_obo = tmp_path / "mondo.obo"
    mondo_obo.write_text(
        "format-version: 1.2\ndata-version: test-m\n\n"
        "[Term]\nid: MONDO:0000001\nname: disease\n\n"
        "[Term]\nid: MONDO:0000002\nname: subdisease\n"
        "is_a: MONDO:0000001\n"
        "is_a: BFO:0000001\n"
        "relationship: part_of MONDO:0000001\n"
        "relationship: BFO:0000050 MONDO:0000001\n",
        encoding="utf-8",
    )
    _terms_m, _st_m, hdr_m = builder.parse_ontology(mondo_obo, "mondo", excl)
    assert hdr_m["parents"] == [("MONDO:0000002", "BFO:0000001", "is_a"), ("MONDO:0000002", "MONDO:0000001", "is_a")]

    cl_obo = tmp_path / "cl.obo"
    cl_obo.write_text(
        "format-version: 1.2\ndata-version: test-cl\n\n"
        "[Term]\nid: CL:0000001\nname: cell\n\n"
        "[Term]\nid: CL:0000002\nname: hepatocyte\n"
        "is_a: CL:0000001\n"
        "relationship: part_of UBERON:0000001\n"
        "relationship: BFO:0000050 UBERON:0000003\n",
        encoding="utf-8",
    )
    _terms_cl, _st_cl, hdr_cl = builder.parse_ontology(cl_obo, "cl", excl)
    assert hdr_cl["parents"] == [("CL:0000002", "CL:0000001", "is_a")]

    # _write_parents_file drops unimported external targets like BFO:0000001
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    block = builder._write_parents_file(
        out_dir,
        hdr_u["parents"] + hdr_m["parents"],
        {"UBERON:0000001", "UBERON:0000002", "UBERON:0000003", "MONDO:0000001", "MONDO:0000002"},
    )
    assert block["relations"] == 4
    assert block["by_relation"] == {"is_a": 2, "part_of": 2}
    with gzip.open(out_dir / "registry_v1_parents.tsv.gz", "rt", encoding="utf-8") as f:
        lines = [ln.rstrip("\n") for ln in f]
    assert lines == [
        "child_id\tparent_id\trelation",
        "MONDO:0000002\tMONDO:0000001\tis_a",
        "UBERON:0000002\tUBERON:0000001\tis_a",
        "UBERON:0000002\tUBERON:0000003\tpart_of",
        "UBERON:0000003\tUBERON:0000001\tpart_of",
    ]


def test_ancestors_cycle_safety_depth_ordering_and_validation(tmp_path: Path) -> None:
    terms = [
        {"id": "MONDO:0000010", "type": "disease", "name": "node A", "synonyms": []},
        {"id": "MONDO:0000020", "type": "disease", "name": "node B", "synonyms": []},
        {"id": "MONDO:0000030", "type": "disease", "name": "node C", "synonyms": []},
        {"id": "MONDO:0000040", "type": "disease", "name": "root D", "synonyms": []},
    ]
    # Cycle A -> B -> C -> A, plus diamond C -> D and A -> D (if we remove A->D, D is depth 2 via B? No: A->B, A->C, B->D, C->D, and cycle C->A)
    parent_rows = [
        ("MONDO:0000010", "MONDO:0000010", "is_a"),  # self-loop
        ("MONDO:0000010", "MONDO:0000020", "is_a"),
        ("MONDO:0000010", "MONDO:0000030", "is_a"),
        ("MONDO:0000020", "MONDO:0000010", "is_a"),  # 2-cycle
        ("MONDO:0000020", "MONDO:0000040", "is_a"),
        ("MONDO:0000030", "MONDO:0000040", "part_of"),
    ]
    reg = _make_minimal_registry(tmp_path, terms=terms, parent_rows=parent_rows)
    try:
        # Self-loop is excluded from parents_of and ancestors_of
        p_a = reg.parents_of("MONDO:0000010")
        assert [(p["id"], p["relation"]) for p in p_a] == [
            ("MONDO:0000020", "is_a"),
            ("MONDO:0000030", "is_a"),
        ]

        # Cycle terminates safely, excludes self, and preserves BFS depth order with deduplicated diamond root D
        anc = reg.ancestors_of("MONDO:0000010")
        assert [(a["id"], a["depth"], a["relations"]) for a in anc] == [
            ("MONDO:0000020", 1, ["is_a"]),
            ("MONDO:0000030", 1, ["is_a"]),
            ("MONDO:0000040", 2, ["is_a", "part_of"]),
        ]
        assert reg.ancestors_of("MONDO:0000010", max_depth=0) == []
        assert [a["id"] for a in reg.ancestors_of("MONDO:0000010", max_depth=1)] == ["MONDO:0000020", "MONDO:0000030"]
        assert [a["id"] for a in reg.ancestors_of("MONDO:0000010", relations=("is_a",))] == [
            "MONDO:0000020",
            "MONDO:0000030",
            "MONDO:0000040",
        ]
        assert reg.ancestors_of("MONDO:0000010", relations=("part_of",)) == []
        assert reg.ancestors_of("MONDO:0000010", max_depth=None) == anc

        with pytest.raises(ValueError, match="relations"):
            reg.parents_of("MONDO:0000010", relations=())
        with pytest.raises(ValueError, match="relations"):
            reg.ancestors_of("MONDO:0000010", relations=("develops_from",))
        with pytest.raises(ValueError, match="max_depth"):
            reg.ancestors_of("MONDO:0000010", max_depth=-1)
        with pytest.raises(ValueError, match="max_depth"):
            reg.ancestors_of("MONDO:0000010", max_depth=True)  # type: ignore[arg-type]
    finally:
        reg.close()


def test_minimal_sqlite_without_term_parents_and_malformed_parents_tsv(tmp_path: Path) -> None:
    # Minimal SQLite without term_parents table (backward-compatible for synthetic test DBs)
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        "CREATE TABLE terms(seq INTEGER PRIMARY KEY, id TEXT UNIQUE, type TEXT, taxon TEXT, record TEXT);"
        "CREATE TABLE keys(key TEXT, seq INTEGER, rank INTEGER);"
    )
    reg = Registry({"registry_version": "test", "terms": [], "relations": []}, conn, "0" * 64)
    try:
        assert reg.parents_of(TSC1_CHILD) == []
        assert reg.ancestors_of(TSC1_CHILD) == []
    finally:
        reg.close()

    # Manifest without parents block is refused loudly
    no_parents_root = tmp_path / "no_parents_manifest"
    with pytest.raises(RuntimeError, match="no parents block"):
        _make_minimal_registry(
            no_parents_root,
            terms=[{"id": TSC_PARENT, "type": "disease", "name": "tuberous sclerosis", "synonyms": []}],
            include_parents_in_manifest=False,
        )

    # Invalid parents block shapes fail loudly
    base_root = tmp_path / "parents_validation"
    base_reg = _make_minimal_registry(
        base_root,
        terms=[
            {"id": TSC_PARENT, "type": "disease", "name": "tuberous sclerosis", "synonyms": []},
            {"id": TSC1_CHILD, "type": "disease", "name": "tuberous sclerosis 1", "synonyms": []},
        ],
        parent_rows=[(TSC1_CHILD, TSC_PARENT, "is_a")],
    )
    try:
        reg_dir = base_root / "registry"
        plan = compute_v1_index_plan(reg_dir, reg_dir / "seed_terms.yaml")
        assert verify_index_file(plan["index_path"], plan["digest"]) is True
        assert "registry_v1_parents.tsv.gz" in plan["shas"]
    finally:
        base_reg.close()

    manifest_path = base_root / "registry" / "registry_v1_sources.yaml"
    orig_manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    for bad_block in (None, "bad", {}, {"file": "registry_v1_parents.tsv.gz"}, {"sha256": "0" * 64}):
        bad_manifest = copy.deepcopy(orig_manifest)
        bad_manifest["parents"] = bad_block
        manifest_path.write_text(yaml.safe_dump(bad_manifest), encoding="utf-8")
        with pytest.raises(RuntimeError, match="invalid parents block"):
            compute_v1_index_plan(base_root / "registry", base_root / "registry" / "seed_terms.yaml")

    # Parents sha256 mismatch fails loudly, and updating parents + sha256 changes digest and rebuilds index
    bad_sha_manifest = copy.deepcopy(orig_manifest)
    bad_sha_manifest["parents"]["sha256"] = "0" * 64
    manifest_path.write_text(yaml.safe_dump(bad_sha_manifest), encoding="utf-8")
    with pytest.raises(RuntimeError, match="sha256"):
        Registry.load(repo_root=base_root, data_dir=base_root / "registry")

    new_parents_sha = write_gz(
        base_root / "registry" / "registry_v1_parents.tsv.gz",
        f"child_id\tparent_id\trelation\n{TSC1_CHILD}\t{TSC_PARENT}\tis_a\n{PKD_UNRELATED}\t{TSC_PARENT}\tis_a\n",
    )
    updated_manifest = copy.deepcopy(orig_manifest)
    updated_manifest["parents"]["sha256"] = new_parents_sha
    updated_manifest["parents"]["relations"] = 2
    manifest_path.write_text(yaml.safe_dump(updated_manifest), encoding="utf-8")
    new_plan = compute_v1_index_plan(base_root / "registry", base_root / "registry" / "seed_terms.yaml")
    assert new_plan["digest"] != plan["digest"]
    rebuilt_reg = Registry.load(repo_root=base_root, data_dir=base_root / "registry")
    try:
        assert any(p["id"] == TSC_PARENT for p in rebuilt_reg.parents_of(PKD_UNRELATED))
    finally:
        rebuilt_reg.close()

    # Bad header in registry_v1_parents.tsv.gz fails loudly
    bad_hdr_root = tmp_path / "bad_header"
    bad_hdr_reg_dir = bad_hdr_root / "registry"
    bad_hdr_reg_dir.mkdir(parents=True)
    (bad_hdr_reg_dir / "seed_terms.yaml").write_text(
        yaml.safe_dump({"registry_version": "2026.12.ensembl-verified-v0.2", "terms": [], "relations": []}),
        encoding="utf-8",
    )
    t_sha = write_gz(
        bad_hdr_reg_dir / "registry_v1_terms.jsonl.gz",
        json.dumps({"id": TSC_PARENT, "type": "disease", "name": "tuberous sclerosis", "synonyms": []}) + "\n",
    )
    s_sha = write_gz(
        bad_hdr_reg_dir / "registry_v1_species_taxa.jsonl.gz",
        json.dumps({"id": HUMAN, "name": "Homo sapiens", "synonyms": ["human"], "rank": "species", "type": "taxon"}) + "\n",
    )
    o_sha = write_gz(
        bad_hdr_reg_dir / "registry_v1_orthologs.tsv.gz",
        "mouse_gene\thuman_gene\trelation_type\tensembl_homology_type\tmember_type\t"
        "is_high_confidence\tgoc_score\twga_coverage\n",
    )
    p_bad_hdr_sha = write_gz(
        bad_hdr_reg_dir / "registry_v1_parents.tsv.gz",
        f"parent_id\tchild_id\trelation\n{TSC1_CHILD}\t{TSC_PARENT}\tis_a\n",
    )
    (bad_hdr_reg_dir / "registry_v1_sources.yaml").write_text(
        yaml.safe_dump({
            "snapshot": {"file": "registry_v1_terms.jsonl.gz", "sha256": t_sha},
            "orthologs": {
                "file": "registry_v1_orthologs.tsv.gz",
                "sha256": o_sha,
                "taxon": MOUSE,
                "source": "Ensembl Compara",
                "release": "116",
                "relations": 0,
            },
            "species_taxa": {"file": "registry_v1_species_taxa.jsonl.gz", "sha256": s_sha},
            "parents": {"file": "registry_v1_parents.tsv.gz", "sha256": p_bad_hdr_sha, "relations": 1},
        }),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="unexpected header"):
        Registry.load(repo_root=bad_hdr_root, data_dir=bad_hdr_reg_dir)

    # Manifest relation count mismatch fails loudly
    p_valid_sha = write_gz(
        bad_hdr_reg_dir / "registry_v1_parents.tsv.gz",
        f"child_id\tparent_id\trelation\n{TSC1_CHILD}\t{TSC_PARENT}\tis_a\n",
    )
    bad_cnt_manifest = yaml.safe_load((bad_hdr_reg_dir / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    bad_cnt_manifest["parents"] = {"file": "registry_v1_parents.tsv.gz", "sha256": p_valid_sha, "relations": 99}
    (bad_hdr_reg_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(bad_cnt_manifest), encoding="utf-8")
    with pytest.raises(RuntimeError, match="manifest says 99"):
        Registry.load(repo_root=bad_hdr_root, data_dir=bad_hdr_reg_dir)

    # Malformed relation in registry_v1_parents.tsv.gz fails loudly
    bad_dir = tmp_path / "bad_rel"
    with pytest.raises(RuntimeError, match="malformed parent edge"):
        _make_minimal_registry(
            bad_dir,
            terms=[{"id": TSC_PARENT, "type": "disease", "name": "tuberous sclerosis", "synonyms": []}],
            parent_rows=[(TSC1_CHILD, TSC_PARENT, "develops_from")],
        )


def _compile_real_tsc_views(tmp_path: Path) -> Path:
    build_open_targets_tables(OT_FIXTURE, tmp_path / "tables")
    row = {name: None for name in SCHEMAS["assertions"].names}
    row.update(
        assertion_id="kan158-tsc1",
        subject_id=TSC1_HUMAN,
        subject_type="gene",
        subject_name="TSC1",
        object_id=TSC_PARENT,
        object_type="disease",
        object_name="tuberous sclerosis",
        relationship_source="eva",
        original_source="eva",
        aggregator="open_targets",
        release="2026.03",
        publication_ids=[],
        source_tier="T0",
        licence="CC0 1.0",
        licence_layer="open_core",
        score=0.9,
    )
    pq.write_table(pa.Table.from_pylist([row], schema=SCHEMAS["assertions"]), tmp_path / "tsc_contrib.parquet")
    compile_edge_views(
        tmp_path / "tables",
        tmp_path / "views",
        combine=["open_core"],
        contributed=[tmp_path / "tsc_contrib.parquet"],
    )
    return tmp_path / "views"


def test_real_child_disease_links_to_parent_edge_with_parent_match_grade(session_reg: Registry, tmp_path: Path) -> None:
    views = _compile_real_tsc_views(tmp_path / "ot")
    papers_root = tmp_path / "papers"
    ko = {"action": "knockout", "entity": {"kind": "gene", "id": TSC1_MOUSE, "label": "Tsc1"}}
    contexts = [
        {
            "context_id": "child_ctx",
            "taxon": MOUSE,
            "anatomy": [{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}],
            "cell_type": [{"kind": "cell_type", "id": PROXIMAL_TUBULE_CELL, "label": "proximal tubule epithelial cell"}],
            "model_system": "animal_in_vivo",
            "sex": "mixed",
            "age_or_stage": "adult",
            "disease_state": {"kind": "disease", "id": TSC1_CHILD, "label": "tuberous sclerosis 1"},
        },
        {
            "context_id": "unrelated_ctx",
            "taxon": MOUSE,
            "anatomy": [{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}],
            "cell_type": [],
            "model_system": "animal_in_vivo",
            "sex": "mixed",
            "age_or_stage": "adult",
            "disease_state": {"kind": "disease", "id": PKD_UNRELATED, "label": "autosomal dominant polycystic kidney disease"},
        },
    ]
    experiments = [
        {
            "experiment_id": f"e_{cid}",
            "locator": "Figure 1",
            "assay": RNA_SEQ,
            "design": "controlled_laboratory_experiment",
            "context_id": cid,
            "variable": {**ko, "delivery": {"mode": "germline"}},
            "reported_n": 6,
            "reported_unit": "animal",
            "data_availability": {"kind": "not_deposited"},
        }
        for cid in ("child_ctx", "unrelated_ctx")
    ]
    claims = [
        {
            "claim_id": "c01",
            "claim_kind": "biological",
            "subject": ko,
            "predicate": "increases",
            "object": {"kind": "gene", "id": RPS6_MOUSE, "label": "Rps6"},
            "direction": "increase",
            "context_id": "child_ctx",
            "backed_by": ["e_child_ctx"],
            "claim_type": "qualitative_result",
            "asserted_strength": "causal",
            "author_certainty": "demonstrated",
            "significance": "significant",
            "rests_on": "text",
            "locator": {"section": "Results", "quote": "Tsc1 knockout increased Rps6 in tuberous sclerosis 1 kidney."},
            "comparison": {"type": "two_group", "comparator": {"label": "wild-type littermates"}},
        },
        {
            "claim_id": "c02",
            "claim_kind": "biological",
            "subject": ko,
            "predicate": "increases",
            "object": {"kind": "gene", "id": RPS6_MOUSE, "label": "Rps6"},
            "direction": "increase",
            "context_id": "unrelated_ctx",
            "backed_by": ["e_unrelated_ctx"],
            "claim_type": "qualitative_result",
            "asserted_strength": "causal",
            "author_certainty": "demonstrated",
            "significance": "significant",
            "rests_on": "text",
            "locator": {"section": "Results", "quote": "Tsc1 knockout in PKD."},
            "comparison": {"type": "two_group", "comparator": {"label": "wild-type littermates"}},
        },
    ]
    write_paper_entry(
        papers_root,
        "PMC9915801",
        schema_version="0.4",
        contributor="kan158-test",
        agent="a4b",
        model="none",
        title="Synthetic KAN-158 TSC1 subtype paper",
        journal="Synthetic Biology Journal",
        include_doi=False,
        sharded=False,
        models_override=[],
        contexts_override=contexts,
        experiments_override=experiments,
        claims_override=claims,
    )

    v = disease_view(TSC_PARENT, papers_root, views, layer="open_core", reg=session_reg)
    assert v["n_claims"] == 2
    assert v["n_claims_recording_disease"] == 1
    assert v["n_claims_linked"] == 1
    assert v["n_claims_linked_exact"] == 0
    assert v["n_claims_linked_resolved_label"] == 0
    assert v["n_claims_linked_parent_match"] == 1
    assert v["gene_only_links"] == []
    assert [lk["claim_id"] for lk in v["links"]] == ["PMC9915801.c01"]
    assert v["links"][0]["disease_match"] == DISEASE_MATCH_PARENT
    assert v["links"][0]["human_gene_id"] == TSC1_HUMAN
    assert v["parts"]["tissues_affected"]["rows"][0]["disease_match"] == DISEASE_MATCH_PARENT
    assert v["parts"]["cell_types_affected"]["rows"][0]["disease_match"] == DISEASE_MATCH_PARENT
    assert v["parts"]["genes_regulating"]["rows"][0]["disease_match"] == DISEASE_MATCH_PARENT
    rendered_txt = render_disease_view(v)
    assert "parent_match" in rendered_txt
    assert "disease match parent_match" in rendered_txt

    # Export site JSON and check schema + strict count separation + HTML rendering
    export_dir = tmp_path / "export"
    export_site_data([TSC_PARENT], papers_root, views, export_dir, include_share_alike=False, reg=session_reg)
    d_doc = json.loads((export_dir / "MONDO_0001734.json").read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    assert list(jsonschema.Draft202012Validator(schema).iter_errors(d_doc)) == []
    assert d_doc["stats"]["claims_from_papers"] == 0
    assert d_doc["stats"]["tissues_and_cell_types"] == 0
    assert d_doc["coverage"]["genes_with_claims"] == 0
    assert d_doc["claims"][0]["disease_match"] == DISEASE_MATCH_PARENT
    assert d_doc["claims"][0]["disease_match_label"] == "matched via parent disease term"
    tsc1_gene = next(g for g in d_doc["genes"] if g["gene_id"] == TSC1_HUMAN)
    assert tsc1_gene["linked_claims"][0]["disease_match"] == DISEASE_MATCH_PARENT
    assert tsc1_gene["linked_claims"][0]["disease_match_label"] == "matched via parent disease term"
    assert d_doc["tissues"]["tissue"]["affected"][0]["disease_match"] == DISEASE_MATCH_PARENT
    assert d_doc["regulation"][0]["disease_match"] == DISEASE_MATCH_PARENT
    page_html = render_disease_page(d_doc)
    assert '<span class="mark" title="matched via parent disease term">via parent disease</span>' in page_html
    visible = re.sub(r"<[^>]+>", " ", re.sub(r"<script\b.*?</script>|<style\b.*?</style>", " ", page_html, flags=re.S))
    assert not re.search(r"\b[a-z]+_[a-z_]+\b", visible)


def test_multihop_descendant_alias_models_disease_and_no_upward_match(tmp_path: Path) -> None:
    build_open_targets_tables(OT_FIXTURE, tmp_path / "tables")
    compile_edge_views(tmp_path / "tables", tmp_path / "views", combine=["open_core"])
    views = tmp_path / "views"

    reg = with_synth_ot_registry(Registry.load(REPO_ROOT))
    try:
        reg._seed["MONDO:9999000"] = {"id": "MONDO:9999000", "type": "disease", "name": "broad parent condition", "synonyms": []}
        reg._seed["MONDO:9999011"] = {"id": "MONDO:9999011", "type": "disease", "name": "intermediate condition", "synonyms": []}
        reg._seed["MONDO:9999012"] = {"id": "MONDO:9999012", "type": "disease", "name": "leaf subtype condition", "synonyms": ["SYNTH_LEAF_ALIAS"]}
        reg.relations.extend([
            {"subject": SYNTH_DISEASE, "predicate": "is_a", "object": "MONDO:9999000"},
            {"subject": "MONDO:9999011", "predicate": "is_a", "object": SYNTH_DISEASE},
            {"subject": "MONDO:9999012", "predicate": "is_a", "object": "MONDO:9999011"},
        ])

        papers_root = tmp_path / "papers"
        ko = {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_MOUSE_B, "label": "Synth_b"}}
        model = {
            "model_id": "m_leaf",
            "taxon": MOUSE,
            "perturbations": [ko],
            "delivery": {"mode": "germline"},
            "models_disease": [
                {
                    "disease": {"kind": "disease", "id": "MONDO:9999011", "label": "intermediate condition"},
                    "quote": "Model of intermediate subtype.",
                }
            ],
        }
        contexts = [
            {
                "context_id": "ctx_leaf_alias",
                "taxon": MOUSE,
                "anatomy": [{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}],
                "cell_type": [],
                "model_system": "animal_in_vivo",
                "sex": "mixed",
                "age_or_stage": "adult",
                "disease_state": {"kind": "disease", "label": "SYNTH_LEAF_ALIAS"},
            },
            {
                "context_id": "ctx_model_mid",
                "taxon": MOUSE,
                "anatomy": [{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}],
                "cell_type": [],
                "model_system": "animal_in_vivo",
                "sex": "mixed",
                "age_or_stage": "adult",
                "model_id": "m_leaf",
            },
            {
                "context_id": "ctx_parent_upward",
                "taxon": MOUSE,
                "anatomy": [],
                "cell_type": [],
                "model_system": "animal_in_vivo",
                "sex": "mixed",
                "age_or_stage": "adult",
                "disease_state": {"kind": "disease", "id": "MONDO:9999000", "label": "broad parent condition"},
            },
            {
                "context_id": "ctx_ds_only",
                "taxon": HUMAN,
                "anatomy": [],
                "cell_type": [],
                "model_system": "human_in_vivo",
                "sex": "mixed",
                "age_or_stage": "adult",
                "disease_state": {"kind": "disease", "id": "MONDO:9999012", "label": "leaf subtype condition"},
            },
            {
                "context_id": "ctx_unrelated",
                "taxon": HUMAN,
                "anatomy": [],
                "cell_type": [],
                "model_system": "human_in_vivo",
                "sex": "mixed",
                "age_or_stage": "adult",
                "disease_state": {"kind": "disease", "id": SYNTH_DISEASE_ALT, "label": "synthetic fixture condition B"},
            },
        ]
        experiments = [
            {
                "experiment_id": f"e_{cid}",
                "locator": "Figure 1",
                "assay": RNA_SEQ,
                "design": "controlled_laboratory_experiment",
                "context_id": cid,
                **(
                    {"variable": ko}
                    if cid == "ctx_model_mid"
                    else (
                        {"variable": {**ko, "delivery": {"mode": "germline"}}}
                        if cid in ("ctx_leaf_alias", "ctx_parent_upward")
                        else {}
                    )
                ),
                "reported_n": 6,
                "reported_unit": "animal",
                "data_availability": {"kind": "not_deposited"},
            }
            for cid in ("ctx_leaf_alias", "ctx_model_mid", "ctx_parent_upward", "ctx_ds_only", "ctx_unrelated")
        ]
        claims = [
            # 1. Multi-hop leaf alias (MONDO:9999012 -> MONDO:9999011 -> MONDO:9999001) -> parent_match
            {
                "claim_id": "c01",
                "claim_kind": "biological",
                "subject": ko,
                "predicate": "increases",
                "object": {"kind": "gene", "id": SYNTH_MOUSE_OBJ, "label": "Synth_obj"},
                "direction": "increase",
                "context_id": "ctx_leaf_alias",
                "backed_by": ["e_ctx_leaf_alias"],
                "claim_type": "qualitative_result",
                "asserted_strength": "causal",
                "author_certainty": "demonstrated",
                "significance": "significant",
                "rests_on": "text",
                "locator": {"section": "Results", "quote": "Leaf subtype alias increases target."},
                "comparison": {"type": "two_group", "comparator": {"label": "WT"}},
            },
            # 2. models_disease on intermediate child MONDO:9999011 -> parent_match
            {
                "claim_id": "c02",
                "claim_kind": "biological",
                "subject": ko,
                "predicate": "increases",
                "object": {"kind": "measured_outcome", "label": "pathway readout"},
                "direction": "increase",
                "context_id": "ctx_model_mid",
                "backed_by": ["e_ctx_model_mid"],
                "claim_type": "qualitative_result",
                "asserted_strength": "causal",
                "author_certainty": "demonstrated",
                "significance": "significant",
                "rests_on": "text",
                "locator": {"section": "Results", "quote": "Model of intermediate subtype."},
                "comparison": {"type": "two_group", "comparator": {"label": "WT"}},
            },
            # 3. Broader parent disease MONDO:9999000 must NOT match narrower child SYNTH_DISEASE
            {
                "claim_id": "c03",
                "claim_kind": "biological",
                "subject": ko,
                "predicate": "increases",
                "object": {"kind": "measured_outcome", "label": "upward readout"},
                "direction": "increase",
                "context_id": "ctx_parent_upward",
                "backed_by": ["e_ctx_parent_upward"],
                "claim_type": "qualitative_result",
                "asserted_strength": "causal",
                "author_certainty": "demonstrated",
                "significance": "significant",
                "rests_on": "text",
                "locator": {"section": "Results", "quote": "Broader parent must not leak downward."},
                "comparison": {"type": "two_group", "comparator": {"label": "WT"}},
            },
            # 4. Non-gene claim on leaf subtype -> disease_context_links with parent_match
            {
                "claim_id": "c04",
                "claim_kind": "biological",
                "subject": {"kind": "measured_outcome", "label": "serum marker"},
                "predicate": "differs_between",
                "object": {"kind": "disease", "id": "MONDO:9999012", "label": "leaf subtype condition"},
                "direction": "increase",
                "context_id": "ctx_ds_only",
                "backed_by": ["e_ctx_ds_only"],
                "claim_type": "qualitative_result",
                "asserted_strength": "associational",
                "author_certainty": "demonstrated",
                "significance": "significant",
                "rests_on": "text",
                "locator": {"section": "Results", "quote": "Serum marker elevated in leaf subtype."},
                "comparison": {"type": "two_group", "comparator": {"label": "healthy"}},
            },
            # 5. Unrelated disease -> must not link
            {
                "claim_id": "c05",
                "claim_kind": "biological",
                "subject": {"kind": "rna", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"},
                "predicate": "differs_between",
                "object": {"kind": "disease", "id": SYNTH_DISEASE_ALT, "label": "synthetic fixture condition B"},
                "direction": "increase",
                "context_id": "ctx_unrelated",
                "backed_by": ["e_ctx_unrelated"],
                "claim_type": "qualitative_result",
                "asserted_strength": "associational",
                "author_certainty": "demonstrated",
                "significance": "significant",
                "rests_on": "text",
                "locator": {"section": "Results", "quote": "Unrelated disease B."},
                "comparison": {"type": "two_group", "comparator": {"label": "healthy"}},
            },
        ]
        write_paper_entry(
            papers_root,
            "PMC9915802",
            schema_version="0.4",
            contributor="kan158-test",
            agent="a4b",
            model="none",
            title="Synthetic KAN-158 multi-hop paper",
            journal="Synthetic Biology Journal",
            include_doi=False,
            sharded=False,
            models_override=[model],
            contexts_override=contexts,
            experiments_override=experiments,
            claims_override=claims,
        )

        v = disease_view(SYNTH_DISEASE, papers_root, views, layer="open_core", reg=reg)
        assert v["n_claims_linked"] == 2
        assert v["n_claims_linked_exact"] == 0
        assert v["n_claims_linked_resolved_label"] == 0
        assert v["n_claims_linked_parent_match"] == 2
        assert {lk["claim_id"] for lk in v["links"]} == {"PMC9915802.c01", "PMC9915802.c02"}
        assert all(lk["disease_match"] == DISEASE_MATCH_PARENT for lk in v["links"])
        assert [dc["claim_id"] for dc in v["disease_context_links"]] == ["PMC9915802.c04"]
        assert v["disease_context_links"][0]["disease_match"] == DISEASE_MATCH_PARENT
        assert v["disease_context_links"][0]["matched_label"] == "MONDO:9999012"
        assert v["parts"]["tissues_affected"]["rows"][0]["disease_match"] == DISEASE_MATCH_PARENT

        # Exact + parent_match mixed on tissue row produces "mixed"
        exact_papers = stage_synth_kan129_papers(tmp_path / "exact_and_child", subdir="papers")
        exp_doc = yaml.safe_load((exact_papers / "PMC9900129" / "experiments.yaml").read_text(encoding="utf-8"))
        exp_doc["contexts"].append({
            **exp_doc["contexts"][0],
            "context_id": "ctx_child",
            "disease_state": {"kind": "disease", "id": "MONDO:9999011", "label": "intermediate condition"},
        })
        exp_doc["experiments"].append({
            **exp_doc["experiments"][0],
            "experiment_id": "PMC9900129.e02",
            "context_id": "ctx_child",
        })
        (exact_papers / "PMC9900129" / "experiments.yaml").write_text(yaml.safe_dump(exp_doc, sort_keys=False), encoding="utf-8")
        claims_doc = yaml.safe_load((exact_papers / "PMC9900129" / "claims.yaml").read_text(encoding="utf-8"))
        claims_doc["claims"][1]["context_id"] = "ctx_child"
        claims_doc["claims"][1]["backed_by"] = ["PMC9900129.e02"]
        (exact_papers / "PMC9900129" / "claims.yaml").write_text(yaml.safe_dump(claims_doc, sort_keys=False), encoding="utf-8")

        vm = disease_view(SYNTH_DISEASE, exact_papers, views, layer="open_core", reg=reg)
        assert vm["n_claims_linked"] == 2
        assert vm["n_claims_linked_exact"] == 1
        assert vm["n_claims_linked_parent_match"] == 1
        assert vm["parts"]["tissues_affected"]["rows"][0]["disease_match"] == "mixed"

        # Precedence: when disease_state and models_disease match with different kinds, exact_id beats parent_match
        prec_papers = tmp_path / "precedence_papers"
        prec_models = [
            {
                "model_id": "m_exact",
                "taxon": MOUSE,
                "perturbations": [ko],
                "delivery": {"mode": "germline"},
                "models_disease": [
                    {"disease": {"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME}, "quote": "Exact model."}
                ],
            },
            {
                "model_id": "m_parent",
                "taxon": MOUSE,
                "perturbations": [ko],
                "delivery": {"mode": "germline"},
                "models_disease": [
                    {"disease": {"kind": "disease", "id": "MONDO:9999011", "label": "intermediate condition"}, "quote": "Child model."}
                ],
            },
        ]
        prec_contexts = [
            {
                "context_id": "ctx_ds_parent_md_exact",
                "taxon": MOUSE,
                "anatomy": [],
                "cell_type": [],
                "model_system": "animal_in_vivo",
                "sex": "mixed",
                "age_or_stage": "adult",
                "model_id": "m_exact",
                "disease_state": {"kind": "disease", "id": "MONDO:9999011", "label": "intermediate condition"},
            },
            {
                "context_id": "ctx_ds_exact_md_parent",
                "taxon": MOUSE,
                "anatomy": [],
                "cell_type": [],
                "model_system": "animal_in_vivo",
                "sex": "mixed",
                "age_or_stage": "adult",
                "model_id": "m_parent",
                "disease_state": {"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME},
            },
        ]
        prec_experiments = [
            {
                "experiment_id": f"e_{cid}",
                "locator": "Figure 1",
                "assay": RNA_SEQ,
                "design": "controlled_laboratory_experiment",
                "context_id": cid,
                "variable": ko,
                "reported_n": 6,
                "reported_unit": "animal",
                "data_availability": {"kind": "not_deposited"},
            }
            for cid in ("ctx_ds_parent_md_exact", "ctx_ds_exact_md_parent")
        ]
        prec_claims = [
            {
                "claim_id": f"c0{i}",
                "claim_kind": "biological",
                "subject": ko,
                "predicate": "increases",
                "object": {"kind": "measured_outcome", "label": "precedence readout"},
                "direction": "increase",
                "context_id": cid,
                "backed_by": [f"e_{cid}"],
                "claim_type": "qualitative_result",
                "asserted_strength": "causal",
                "author_certainty": "demonstrated",
                "significance": "significant",
                "rests_on": "text",
                "locator": {"section": "Results", "quote": "Precedence claim."},
                "comparison": {"type": "two_group", "comparator": {"label": "WT"}},
            }
            for i, cid in enumerate(("ctx_ds_parent_md_exact", "ctx_ds_exact_md_parent"), start=1)
        ]
        write_paper_entry(
            prec_papers,
            "PMC9915809",
            schema_version="0.4",
            contributor="kan158-test",
            agent="a4b",
            model="none",
            title="Synthetic precedence paper",
            journal="Synthetic Biology Journal",
            include_doi=False,
            sharded=False,
            models_override=prec_models,
            contexts_override=prec_contexts,
            experiments_override=prec_experiments,
            claims_override=prec_claims,
        )
        vp = disease_view(SYNTH_DISEASE, prec_papers, views, layer="open_core", reg=reg)
        assert vp["n_claims_linked"] == 2
        assert vp["n_claims_linked_exact"] == 2
        assert vp["n_claims_linked_parent_match"] == 0
        assert all(lk["disease_match"] == DISEASE_MATCH for lk in vp["links"])
    finally:
        reg.close()


def _stage_mixed_match_site_test(
    tmp_path: Path,
    *,
    paper_id: str,
    contexts_spec: list[tuple[str, dict[str, Any]]],
    include_alias_on_synth: bool = False,
) -> tuple[dict[str, Any], str, str]:
    build_open_targets_tables(OT_FIXTURE, tmp_path / "tables")
    compile_edge_views(tmp_path / "tables", tmp_path / "views", combine=["open_core"])
    views = tmp_path / "views"

    reg = with_synth_ot_registry(Registry.load(REPO_ROOT))
    try:
        if include_alias_on_synth:
            reg._seed[SYNTH_DISEASE] = {
                **reg._seed[SYNTH_DISEASE],
                "synonyms": list(dict.fromkeys([*reg._seed[SYNTH_DISEASE].get("synonyms", []), "SYNTH_EXACT_ALIAS"])),
            }
        reg._seed["MONDO:9999011"] = {
            "id": "MONDO:9999011",
            "type": "disease",
            "name": "intermediate condition",
            "synonyms": [],
        }
        reg.relations.append({"subject": "MONDO:9999011", "predicate": "is_a", "object": SYNTH_DISEASE})

        ko = {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_MOUSE_B, "label": "Synth_b"}}
        contexts = [
            {
                "context_id": cid,
                "taxon": MOUSE,
                "anatomy": [{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}],
                "cell_type": [{"kind": "cell_type", "id": PROXIMAL_TUBULE_CELL, "label": "epithelial cell of proximal tubule"}],
                "model_system": "animal_in_vivo",
                "sex": "mixed",
                "age_or_stage": "adult",
                "disease_state": state,
            }
            for cid, state in contexts_spec
        ]
        experiments = [
            {
                "experiment_id": f"e_{cid}",
                "locator": "Figure 1",
                "assay": RNA_SEQ,
                "design": "controlled_laboratory_experiment",
                "context_id": cid,
                "variable": {**ko, "delivery": {"mode": "germline"}},
                "reported_n": 6,
                "reported_unit": "animal",
                "data_availability": {"kind": "not_deposited"},
            }
            for cid, _ in contexts_spec
        ]
        claims = [
            {
                "claim_id": f"c{idx:02d}",
                "claim_kind": "biological",
                "subject": ko,
                "predicate": "increases",
                "object": {"kind": "measured_outcome", "label": "shared pathway score"},
                "direction": "increase",
                "context_id": cid,
                "backed_by": [f"e_{cid}"],
                "claim_type": "qualitative_result",
                "asserted_strength": "causal",
                "author_certainty": "demonstrated",
                "significance": "significant",
                "rests_on": "text",
                "locator": {"section": "Results", "quote": f"Shared pathway readout in context {idx}."},
                "comparison": {"type": "two_group", "comparator": {"label": "WT"}},
            }
            for idx, (cid, _) in enumerate(contexts_spec, start=1)
        ]
        papers_root = tmp_path / "papers"
        write_paper_entry(
            papers_root,
            paper_id,
            schema_version="0.4",
            contributor="kan158-test",
            agent="a4b",
            model="none",
            title=f"Synthetic mixed-match paper {paper_id}",
            journal="Synthetic Biology Journal",
            include_doi=False,
            sharded=False,
            models_override=[],
            contexts_override=contexts,
            experiments_override=experiments,
            claims_override=claims,
        )

        export_dir = tmp_path / "export"
        export_site_data([SYNTH_DISEASE], papers_root, views, export_dir, include_share_alike=False, reg=reg)
        d_doc = json.loads((export_dir / f"{SYNTH_DISEASE_RAW}.json").read_text(encoding="utf-8"))
        schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
        assert list(jsonschema.Draft202012Validator(schema).iter_errors(d_doc)) == []

        site_dir = tmp_path / "site"
        build_site([SYNTH_DISEASE], papers_root, views, site_dir, include_share_alike=False, reg=reg)
        built_html = (site_dir / f"{SYNTH_DISEASE_RAW}.html").read_text(encoding="utf-8")
        rendered_html = render_disease_page(d_doc)
        return d_doc, rendered_html, built_html
    finally:
        reg.close()


def test_mixed_resolved_label_and_parent_match_site_export_and_html(tmp_path: Path) -> None:
    d_doc, rendered_html, built_html = _stage_mixed_match_site_test(
        tmp_path,
        paper_id="PMC9915803",
        include_alias_on_synth=True,
        contexts_spec=[
            ("ctx_alias", {"kind": "disease", "label": "SYNTH_EXACT_ALIAS"}),
            ("ctx_parent", {"kind": "disease", "id": "MONDO:9999011", "label": "intermediate condition"}),
        ],
    )

    assert d_doc["stats"]["claims_from_papers"] == 0
    assert d_doc["stats"]["tissues_and_cell_types"] == 0
    assert d_doc["coverage"]["genes_with_claims"] == 0

    expected_label = "resolved canonical disease alias and matched via parent disease term"
    expected_badge = "resolved alias and via parent disease"
    assert d_doc["tissues"]["tissue"]["affected"][0]["disease_match"] == "mixed"
    assert d_doc["tissues"]["tissue"]["affected"][0]["disease_match_label"] == expected_label
    assert d_doc["tissues"]["cell_type"]["affected"][0]["disease_match"] == "mixed"
    assert d_doc["tissues"]["cell_type"]["affected"][0]["disease_match_label"] == expected_label
    assert [r.get("disease_match") for r in d_doc["regulation"]] == ["resolved_label", "parent_match"]
    assert d_doc["regulation"][0]["disease_match_label"] == "resolved canonical disease alias"
    assert d_doc["regulation"][1]["disease_match_label"] == "matched via parent disease term"
    mixed_edges = [ed for ed in d_doc["map"]["edges"] if ed.get("disease_match") == "mixed"]
    assert len(mixed_edges) >= 3
    assert all(ed["disease_match_label"] == expected_label for ed in mixed_edges)

    doc_text = json.dumps(d_doc)
    assert "exact MONDO ID" not in doc_text
    assert "exact ID and resolved alias" not in doc_text
    for page_html in (rendered_html, built_html):
        assert expected_label in page_html
        assert expected_badge in page_html
        assert "exact MONDO ID and resolved canonical disease alias" not in page_html
        assert "exact ID and resolved alias" not in page_html
        visible = re.sub(r"<[^>]+>", " ", re.sub(r"<script\b.*?</script>|<style\b.*?</style>", " ", page_html, flags=re.S))
        assert not re.search(r"\b[a-z]+_[a-z_]+\b", visible)


def test_mixed_exact_id_and_parent_match_site_export_and_html(tmp_path: Path) -> None:
    d_doc, rendered_html, built_html = _stage_mixed_match_site_test(
        tmp_path,
        paper_id="PMC9915804",
        contexts_spec=[
            ("ctx_exact", {"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME}),
            ("ctx_parent", {"kind": "disease", "id": "MONDO:9999011", "label": "intermediate condition"}),
        ],
    )

    assert d_doc["stats"]["claims_from_papers"] == 1
    assert d_doc["stats"]["tissues_and_cell_types"] == 2
    assert d_doc["coverage"]["genes_with_claims"] == 1

    expected_label = "exact MONDO ID and matched via parent disease term"
    expected_badge = "exact ID and via parent disease"
    assert d_doc["tissues"]["tissue"]["affected"][0]["disease_match"] == "mixed"
    assert d_doc["tissues"]["tissue"]["affected"][0]["disease_match_label"] == expected_label
    assert d_doc["tissues"]["cell_type"]["affected"][0]["disease_match"] == "mixed"
    assert d_doc["tissues"]["cell_type"]["affected"][0]["disease_match_label"] == expected_label
    assert [r.get("disease_match") for r in d_doc["regulation"]] == [None, "parent_match"]
    assert d_doc["regulation"][1]["disease_match_label"] == "matched via parent disease term"
    mixed_edges = [ed for ed in d_doc["map"]["edges"] if ed.get("disease_match") == "mixed"]
    assert len(mixed_edges) >= 3
    assert all(ed["disease_match_label"] == expected_label for ed in mixed_edges)

    doc_text = json.dumps(d_doc)
    assert "exact MONDO ID and resolved canonical disease alias" not in doc_text
    assert "exact ID and resolved alias" not in doc_text
    for page_html in (rendered_html, built_html):
        assert expected_label in page_html
        assert expected_badge in page_html
        assert "exact MONDO ID and resolved canonical disease alias" not in page_html
        assert "exact ID and resolved alias" not in page_html
        visible = re.sub(r"<[^>]+>", " ", re.sub(r"<script\b.*?</script>|<style\b.*?</style>", " ", page_html, flags=re.S))
        assert not re.search(r"\b[a-z]+_[a-z_]+\b", visible)


def test_mixed_all_three_match_kinds_site_export_and_html(tmp_path: Path) -> None:
    d_doc, rendered_html, built_html = _stage_mixed_match_site_test(
        tmp_path,
        paper_id="PMC9915805",
        include_alias_on_synth=True,
        contexts_spec=[
            ("ctx_exact", {"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME}),
            ("ctx_alias", {"kind": "disease", "label": "SYNTH_EXACT_ALIAS"}),
            ("ctx_parent", {"kind": "disease", "id": "MONDO:9999011", "label": "intermediate condition"}),
        ],
    )

    assert d_doc["stats"]["claims_from_papers"] == 1
    assert d_doc["stats"]["tissues_and_cell_types"] == 2
    assert d_doc["coverage"]["genes_with_claims"] == 1

    expected_label = "exact MONDO ID, resolved canonical disease alias and matched via parent disease term"
    expected_badge = "exact ID, resolved alias and via parent disease"
    assert d_doc["tissues"]["tissue"]["affected"][0]["disease_match"] == "mixed"
    assert d_doc["tissues"]["tissue"]["affected"][0]["disease_match_label"] == expected_label
    assert d_doc["tissues"]["cell_type"]["affected"][0]["disease_match"] == "mixed"
    assert d_doc["tissues"]["cell_type"]["affected"][0]["disease_match_label"] == expected_label
    assert [r.get("disease_match") for r in d_doc["regulation"]] == [None, "resolved_label", "parent_match"]
    assert d_doc["regulation"][1]["disease_match_label"] == "resolved canonical disease alias"
    assert d_doc["regulation"][2]["disease_match_label"] == "matched via parent disease term"
    mixed_edges = [ed for ed in d_doc["map"]["edges"] if ed.get("disease_match") == "mixed"]
    assert len(mixed_edges) >= 3
    assert all(ed["disease_match_label"] == expected_label for ed in mixed_edges)
    for page_html in (rendered_html, built_html):
        assert expected_label in page_html
        assert expected_badge in page_html
        assert "exact MONDO ID and resolved canonical disease alias" not in page_html
        assert "exact ID and resolved alias" not in page_html

    # Verify render_disease_page on mixed regulation/claim rows and label-less legacy mixed fallback
    patched = copy.deepcopy(d_doc)
    patched["regulation"][0]["disease_match"] = "mixed"
    patched["regulation"][0]["disease_match_label"] = "exact MONDO ID and matched via parent disease term"
    patched["claims"][0]["disease_match"] = "mixed"
    patched["claims"][0]["disease_match_label"] = "resolved canonical disease alias and matched via parent disease term"
    patched["tissues"]["tissue"]["affected"][0].pop("disease_match_label", None)
    patched_html = render_disease_page(patched)
    assert "exact ID and via parent disease" in patched_html
    assert "resolved alias and via parent disease" in patched_html
    assert "mixed match" in patched_html
    assert "exact MONDO ID and resolved canonical disease alias" not in patched_html
    assert "exact ID and resolved alias" not in patched_html
