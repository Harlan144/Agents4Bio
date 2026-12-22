"""KAN-146: Claim equivalence helper & benchmark suite on real corpus and canonical structural pairs."""

from __future__ import annotations

import copy
import decimal
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from typing import Any

import numpy as np
import pandas as pd
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from a4b._common import DATASETS_PACKAGES  # noqa: E402
from a4b.blind_pass import compare_claim_sets  # noqa: E402
from a4b.claim_identity import (  # noqa: E402
    _is_missing_scalar,
    _resolve_gene_label_ids,
    within_entry_possible_duplicates,
)
from a4b.compiler import (  # noqa: E402
    CLAIM_EQUIVALENCE_JOBS,
    blind_pass_finding_key,
    claim_thing,
    claims_equivalent,
    explain_claim_equivalence,
)
from a4b.map_postprocess import build_id_aliases, load_map_aliases  # noqa: E402
from a4b.normaliser import read_entry  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import association_key, entry_marks, label_modification_cue, validate_entry  # noqa: E402
from a4b.site import claims_map, claims_map_input  # noqa: E402
from conftest import REAL_CORPUS_PINNED_PAPERS, select_corpus_sample  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    HUMAN,
    MOUSE,
    SYNTH_DISEASE,
    SYNTH_DISEASE_ALT,
    SYNTH_GENE_A,
    SYNTH_GENE_B,
    patch_registry_load,
    with_synth_ot_registry,
)

PAPERS_DIR = REPO_ROOT / "papers"
TSC2_HS = "ENSG00000103197"
TSC1_HS = "ENSG00000165699"
FBXL8_HS = "ENSG00000135722"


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
def corpus_data(reg: Registry, tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    all_paper_dirs = sorted(p.parent for p in PAPERS_DIR.glob("*/*/paper.yaml"))
    sampled_dirs = select_corpus_sample(
        all_paper_dirs,
        pinned_keys=REAL_CORPUS_PINNED_PAPERS,
        key=lambda p: p.relative_to(PAPERS_DIR).as_posix(),
    )
    if len(sampled_dirs) == len(all_paper_dirs):
        papers_root = PAPERS_DIR
    else:
        papers_root = tmp_path_factory.mktemp("kan146_papers")
        for src_dir in sampled_dirs:
            shutil.copytree(src_dir, papers_root / src_dir.relative_to(PAPERS_DIR))
    rows, years, left_out = claims_map_input(papers_root, reg)
    cm = claims_map(rows, years, left_out, reg)
    by_cid = {r["claim_id"]: r for r in rows}
    return {"rows": rows, "years": years, "left_out": left_out, "cm": cm, "by_cid": by_cid}


def _write_v04_paper(
    papers_root: Path,
    paper_id: str,
    *,
    contexts: list[dict[str, Any]],
    experiments: list[dict[str, Any]],
    claims: list[dict[str, Any]],
    models: list[dict[str, Any]] | None = None,
    year: int = 2025,
) -> Path:
    dest = papers_root / paper_id[:7] / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.4", "paper_id": paper_id}
    paper_doc = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmcid": paper_id,
        "title": f"Synthetic study {paper_id}",
        "year": year,
        "journal": "Journal of Synthetic Biology",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {"contributor": "kan146_test", "agent": "test-agent", "model": "none"},
    }
    (dest / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (dest / "experiments.yaml").write_text(
        yaml.safe_dump({**head, "models": models or [], "contexts": contexts, "experiments": experiments}, sort_keys=False),
        encoding="utf-8",
    )
    (dest / "claims.yaml").write_text(
        yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False),
        encoding="utf-8",
    )
    return dest


def _ctx(
    context_id: str = "ctx1",
    *,
    taxon: str = HUMAN,
    disease_state: Any = None,
    anatomy: list[dict[str, Any]] | None = None,
    cell_line: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "context_id": context_id,
        "taxon": taxon,
        "anatomy": anatomy if anatomy is not None else [],
        "cell_type": [],
        "model_system": "human_in_vivo" if taxon == HUMAN else "animal_in_vivo",
        "sex": "not_reported",
        "age_or_stage": "not_reported",
    }
    if disease_state is not None:
        out["disease_state"] = disease_state
    if cell_line is not None:
        out["cell_line"] = cell_line
    return out


def _exp(
    experiment_id: str = "e1",
    *,
    context_id: str = "ctx1",
    design: str = "cross_sectional",
    dataset_id: str | None = None,
    variable: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "experiment_id": experiment_id,
        "locator": "Figure 1",
        "assay": "UNRESOLVED:synthetic assay",
        "design": design,
        "context_id": context_id,
        "reported_n": 10,
        "reported_unit": "donor",
    }
    if variable is not None:
        out["variable"] = variable
    if dataset_id is not None:
        out["data_availability"] = {"kind": "deposited_accession", "accession_or_file": dataset_id}
        out["datasets"] = [
            {
                "dataset_id": dataset_id,
                "repository": "GEO",
                "use": "deposited",
                "described_as": f"Synthetic dataset {dataset_id}",
                "source_kind": "repository",
                "locatable": True,
            }
        ]
    else:
        out["data_availability"] = {"kind": "not_deposited", "accession_or_file": None}
    return out


def _claim(
    claim_id: str,
    subject: dict[str, Any],
    predicate: str,
    obj: dict[str, Any],
    direction: str,
    *,
    context_id: str = "ctx1",
    backed_by: list[str] | None = None,
    comparison: dict[str, Any] | None = None,
    conditions: list[dict[str, Any]] | None = None,
    claim_type: str = "qualitative_result",
    significance: str = "significant",
    asserted_strength: str = "associational",
    author_certainty: str = "demonstrated",
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "claim_id": claim_id,
        "subject": subject,
        "predicate": predicate,
        "object": obj,
        "direction": direction,
        "context_id": context_id,
        "claim_type": claim_type,
        "asserted_strength": asserted_strength,
        "author_certainty": author_certainty,
        "backed_by": backed_by or ["e1"],
        "rests_on": "text",
        "locator": {"section": "Results", "quote": f"Synthetic finding {claim_id}."},
    }
    if claim_type != "open_question":
        out["significance"] = significance
    if comparison is not None:
        out["comparison"] = comparison
    if conditions is not None:
        out["conditions"] = conditions
    return out


def _compile_pair(
    tmp_path: Path,
    reg: Registry,
    *,
    paper_a: dict[str, Any],
    paper_b: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    root = tmp_path / "papers"
    _write_v04_paper(root, **paper_a)
    _write_v04_paper(root, **paper_b)
    for pid in (paper_a["paper_id"], paper_b["paper_id"]):
        assert validate_entry(root / pid[:7] / pid, REPO_ROOT, reg=reg) == []
    rows, years, left_out = claims_map_input(root, reg)
    cm = claims_map(rows, years, left_out, reg)
    by_pid = {r["paper_id"]: r for r in rows}
    return by_pid[paper_a["paper_id"]], by_pid[paper_b["paper_id"]], cm


# ---------------------------------------------------------------- 1. Real-corpus parity sanity & invented structural pairs (F7)


def _promotable_claims_for_link(lk: dict[str, Any], by_cid: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    is_conceptual = lk.get("is_conceptual") is True
    out: list[dict[str, Any]] = []
    for paper in lk["papers"]:
        for cl in paper["claims"]:
            row = by_cid[cl["claim_id"]]
            if row.get("claim_type") == "open_question":
                continue
            if row.get("paper_retracted") or row.get("verification_status") == "disputed":
                continue
            if is_conceptual and row.get("claim_type") not in ("quantitative_result", "qualitative_result"):
                continue
            out.append(row)
    return out


def _assert_link_matches_claim_equivalence(
    lk: dict[str, Any],
    by_cid: dict[str, dict[str, Any]],
    reg: Registry,
) -> None:
    lk_cids = [cl["claim_id"] for p in lk["papers"] for cl in p["claims"]]
    assert len(lk_cids) >= 2
    anchor = by_cid[lk_cids[0]]
    assert claims_equivalent(anchor, by_cid[lk_cids[1]], reg=reg, repo_root=REPO_ROOT) is True
    for other_cid in lk_cids[1:]:
        ev = explain_claim_equivalence(anchor, by_cid[other_cid], reg=reg, repo_root=REPO_ROOT)
        assert ev["equivalent"] is True
        assert ev["link_key_a"] == lk["key"]
        assert ev["link_key_b"] == lk["key"]

    promotable = _promotable_claims_for_link(lk, by_cid)
    reps: list[dict[str, Any]] = []
    seen_sigs: set[tuple[str, bool, frozenset[str], frozenset[str], str]] = set()
    for row in promotable:
        raw_ds = row.get("dataset_ids")
        raw_nds = row.get("named_dataset_ids")
        raw_eds = row.get("entry_dataset_ids")
        ds_list = json.loads(raw_ds) if isinstance(raw_ds, str) else raw_ds
        nds_list = (
            json.loads(raw_nds)
            if isinstance(raw_nds, str)
            else (raw_nds if raw_nds is not None else (ds_list or []))
        )
        eds_list = json.loads(raw_eds) if isinstance(raw_eds, str) else (raw_eds or [])
        sig = (
            str(row["paper_id"]),
            ds_list is not None,
            frozenset(str(d).casefold() for d in nds_list),
            frozenset(str(d).casefold() for d in eds_list),
            str(row["direction"]),
        )
        if sig not in seen_sigs:
            seen_sigs.add(sig)
            reps.append(row)

    found_edge_pair = False
    for i in range(len(reps)):
        for j in range(i + 1, len(reps)):
            if reps[i]["paper_id"] == reps[j]["paper_id"]:
                continue
            ev = explain_claim_equivalence(reps[i], reps[j], reg=reg, repo_root=REPO_ROOT)
            assert ev["equivalent"] is True
            assert ev["link_key_a"] == lk["key"]
            assert ev["link_key_b"] == lk["key"]
            if ev["projected_status"] == "edge":
                found_edge_pair = True
                break
        if found_edge_pair:
            break

    expected_status = "edge" if found_edge_pair else "claim"
    assert expected_status == lk["status"], (
        f"link {lk['key']!r}: claims_map status={lk['status']!r}, pairwise projected={expected_status!r}"
    )


def test_real_corpus_claims_map_links_agree_with_claim_equivalence(
    reg: Registry,
    corpus_data: dict[str, Any],
) -> None:
    by_cid = corpus_data["by_cid"]
    cm = corpus_data["cm"]
    multi_links = [
        lk for lk in cm["links"]
        if sum(len(p["claims"]) for p in lk["papers"]) >= 2
    ]
    assert multi_links
    for lk in multi_links:
        _assert_link_matches_claim_equivalence(lk, by_cid, reg)


def test_claims_map_link_equivalence_with_multi_claim_first_paper(
    tmp_path: Path,
    reg: Registry,
) -> None:
    gene_a = {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"}
    disease_a = {"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"}
    comp = {"type": "two_group", "comparator": {"label": "healthy donors"}}
    ctx = [_ctx("ctx1", disease_state=disease_a)]

    # Paper 0 has 2 claims and Paper 1 has 1 claim on the same edge link: naive [0],[1] hits same_paper.
    root_a = tmp_path / "multi_first" / "papers"
    _write_v04_paper(
        root_a,
        paper_id="PMC9902001",
        contexts=ctx,
        experiments=[_exp("e1", dataset_id="GSE52001"), _exp("e2", dataset_id="GSE52002")],
        claims=[
            _claim("c1", gene_a, "differs_between", disease_a, "increase", backed_by=["e1"], comparison=comp),
            _claim("c2", gene_a, "differs_between", disease_a, "increase", backed_by=["e2"], comparison=comp),
        ],
    )
    _write_v04_paper(
        root_a,
        paper_id="PMC9902002",
        contexts=ctx,
        experiments=[_exp("e1", dataset_id="GSE52003")],
        claims=[_claim("c1", gene_a, "differs_between", disease_a, "increase", backed_by=["e1"], comparison=comp)],
    )
    for pid in ("PMC9902001", "PMC9902002"):
        assert validate_entry(root_a / pid[:7] / pid, REPO_ROOT, reg=reg) == []
    rows_a, years_a, left_a = claims_map_input(root_a, reg)
    cm_a = claims_map(rows_a, years_a, left_a, reg)
    by_cid_a = {r["claim_id"]: r for r in rows_a}
    assert len(cm_a["links"]) == 1
    lk_a = cm_a["links"][0]
    assert lk_a["status"] == "edge"
    assert len(lk_a["papers"][0]["claims"]) == 2
    assert len(lk_a["papers"][1]["claims"]) == 1
    naive_a = explain_claim_equivalence(
        by_cid_a["PMC9902001.c1"], by_cid_a["PMC9902001.c2"], reg=reg, repo_root=REPO_ROOT
    )
    assert naive_a["same_paper"] is True
    assert naive_a["projected_status"] == "claim"
    _assert_link_matches_claim_equivalence(lk_a, by_cid_a, reg)

    # First cross-paper pair disagrees in direction while the second cross-paper pair agrees and promotes to edge.
    root_b = tmp_path / "cross_order" / "papers"
    _write_v04_paper(
        root_b,
        paper_id="PMC9902003",
        contexts=ctx,
        experiments=[_exp("e1", dataset_id="GSE52004"), _exp("e2", dataset_id="GSE52005")],
        claims=[
            _claim("c1", gene_a, "differs_between", disease_a, "decrease", backed_by=["e1"], comparison=comp),
            _claim("c2", gene_a, "differs_between", disease_a, "increase", backed_by=["e2"], comparison=comp),
        ],
    )
    _write_v04_paper(
        root_b,
        paper_id="PMC9902004",
        contexts=ctx,
        experiments=[_exp("e1", dataset_id="GSE52006")],
        claims=[_claim("c1", gene_a, "differs_between", disease_a, "increase", backed_by=["e1"], comparison=comp)],
    )
    for pid in ("PMC9902003", "PMC9902004"):
        assert validate_entry(root_b / pid[:7] / pid, REPO_ROOT, reg=reg) == []
    rows_b, years_b, left_b = claims_map_input(root_b, reg)
    cm_b = claims_map(rows_b, years_b, left_b, reg)
    by_cid_b = {r["claim_id"]: r for r in rows_b}
    assert len(cm_b["links"]) == 1
    lk_b = cm_b["links"][0]
    assert lk_b["status"] == "edge"
    first_cross = explain_claim_equivalence(
        by_cid_b["PMC9902003.c1"], by_cid_b["PMC9902004.c1"], reg=reg, repo_root=REPO_ROOT
    )
    assert first_cross["same_paper"] is False
    assert first_cross["projected_status"] == "claim"
    _assert_link_matches_claim_equivalence(lk_b, by_cid_b, reg)


def test_invented_near_misses_modalities_forms_adjustments_and_aliases(
    tmp_path: Path,
    reg: Registry,
) -> None:
    gene_a = {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"}
    prot_a = {"kind": "protein", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"}
    rna_a = {"kind": "rna", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"}
    disease_a = {"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"}
    chem = {"kind": "chemical", "id": "CHEBI:9168", "label": "rapamycin"}
    comp_two = {"type": "two_group", "comparator": {"label": "vehicle"}}

    # 1. Cross-paper near-miss: perturbation detail + cell_line/model/delivery context mismatch + direction disagreement
    pert_a = {"action": "overexpression", "entity": gene_a, "detail": "S939A"}
    pert_b = {"action": "overexpression", "entity": gene_a, "detail": "K292R"}
    ctx_a = _ctx("ctx1", cell_line={"kind": "cell_line", "label": "HEK293"})
    ctx_b = _ctx("ctx1", cell_line={"kind": "cell_line", "label": "HeLa"})
    row_c1, row_c2, _ = _compile_pair(
        tmp_path / "cross_near_miss",
        reg,
        paper_a={
            "paper_id": "PMC9901001",
            "contexts": [ctx_a],
            "experiments": [_exp("e1", dataset_id="GSE51001", variable={**pert_a, "delivery": {"mode": "in_culture"}})],
            "claims": [_claim("c1", pert_a, "increases", prot_a, "increase", comparison=comp_two, asserted_strength="causal")],
        },
        paper_b={
            "paper_id": "PMC9901002",
            "contexts": [ctx_b],
            "experiments": [_exp("e1", dataset_id="GSE51002", variable={**pert_b, "delivery": {"mode": "in_culture"}})],
            "claims": [_claim("c1", pert_b, "decreases", prot_a, "decrease", comparison={"type": "continuous"}, asserted_strength="causal")],
        },
    )
    cross = explain_claim_equivalence(row_c1, row_c2, reg=reg, repo_root=REPO_ROOT)
    assert cross["predicate_family_match"] is True
    assert cross["family_a"] == "effect_on"
    assert cross["species_match"] is True
    assert cross["independent"] is True
    assert cross["equivalent"] is False
    assert cross["endpoint_match"] is False
    assert "subject_detail" in cross["endpoint_differences"]
    assert cross["context_match"] is False
    assert "cell_line" in cross["context_differing_fields"]
    assert cross["comparison_match"] is False
    assert cross["directions_agree"] is False
    assert cross["would_form_edge"] is False
    assert cross["projected_status"] == "claim"

    # 2. Gene/RNA/protein modality near-miss: strict keeps apart; job='exploration' with unify_gene_modalities=True unifies
    ctx_plain = _ctx("ctx1")
    pert_chem = {"action": "treatment", "entity": chem}
    c_prot = _claim("c1", pert_chem, "increases", prot_a, "increase", comparison=comp_two, asserted_strength="causal")
    c_rna = _claim("c2", pert_chem, "increases", rna_a, "increase", comparison=comp_two, asserted_strength="causal")
    c_rna_null = _claim("c3", pert_chem, "no_effect_on", rna_a, "null", comparison=comp_two, asserted_strength="causal")

    strict_mod = explain_claim_equivalence(
        c_prot, c_rna, reg=reg, repo_root=REPO_ROOT, context_a=ctx_plain, context_b=ctx_plain, paper_id_a="PMC1", paper_id_b="PMC1"
    )
    assert strict_mod["equivalent"] is False
    assert "object_node" in strict_mod["endpoint_differences"]

    unified_mod = explain_claim_equivalence(
        c_prot, c_rna, job="exploration", reg=reg, repo_root=REPO_ROOT, unify_gene_modalities=True,
        context_a=ctx_plain, context_b=ctx_plain, paper_id_a="PMC1", paper_id_b="PMC1",
    )
    assert unified_mod["equivalent"] is True
    assert unified_mod["matched_via_gene_modality"] is True
    assert unified_mod["directions_agree"] is True

    # 3. Modality-discordant pair in exploration mode: increases protein vs no_effect_on rna
    disc_strict = explain_claim_equivalence(
        c_prot, c_rna_null, reg=reg, repo_root=REPO_ROOT, context_a=ctx_plain, context_b=ctx_plain, paper_id_a="PMC1", paper_id_b="PMC1"
    )
    assert disc_strict["equivalent"] is False
    disc_unified = explain_claim_equivalence(
        c_prot, c_rna_null, job="exploration", reg=reg, repo_root=REPO_ROOT, unify_gene_modalities=True,
        context_a=ctx_plain, context_b=ctx_plain, paper_id_a="PMC1", paper_id_b="PMC1",
    )
    assert disc_unified["equivalent"] is True
    assert disc_unified["predicate_family_match"] is True
    assert disc_unified["directions_agree"] is False
    assert "direction_disagreement" in disc_unified["difference_reasons"]
    assert disc_unified["would_form_edge"] is False

    # 4. Explicit form near-miss: phospho relative_to_total vs total protein
    prot_phospho = {
        "kind": "protein",
        "id": SYNTH_GENE_A,
        "label": "SYNTH_GENE_A",
        "form": {"modifications": [{"type": "phosphorylation", "residue": "T", "position": 389}], "relative_to_total": True},
    }
    c_form = _claim("c1", pert_chem, "decreases", prot_phospho, "decrease", comparison=comp_two, asserted_strength="causal")
    c_total = _claim("c2", pert_chem, "decreases", prot_a, "decrease", comparison=comp_two, asserted_strength="causal")
    form_res = explain_claim_equivalence(
        c_form, c_total, reg=reg, repo_root=REPO_ROOT, context_a=ctx_plain, context_b=ctx_plain, paper_id_a="PMC1", paper_id_b="PMC1"
    )
    assert form_res["equivalent"] is False
    assert "object_form" in form_res["endpoint_differences"]

    # 5. Invented read_entry item input + adjusted_for mismatch
    surv_comp = {"type": "survival", "comparator": {"label": "low expression"}, "adjusted_for": [{"label": "age"}]}
    c_surv = _claim("c1", rna_a, "negatively_associated_with", {"kind": "measured_outcome", "label": "overall survival"},
                    "decrease", comparison=surv_comp)
    entry_dir = _write_v04_paper(
        tmp_path / "entry_adj",
        "PMC9901003",
        contexts=[_ctx("ctx1", disease_state=disease_a)],
        experiments=[_exp("e1")],
        claims=[c_surv],
    )
    assert validate_entry(entry_dir, REPO_ROOT, reg=reg) == []
    ent = read_entry(entry_dir, reg, REPO_ROOT)
    item_surv = ent["claims"][0]
    unadjusted_copy = copy.deepcopy(item_surv["normal"])
    del unadjusted_copy["comparison"]["adjusted_for"]
    adj_res = explain_claim_equivalence(
        item_surv,
        unadjusted_copy,
        reg=reg,
        repo_root=REPO_ROOT,
        entry_a=ent,
        context_b=ent["contexts"][unadjusted_copy["context_id"]],
        model_b=ent["models"].get(ent["contexts"][unadjusted_copy["context_id"]].get("model_id")),
        paper_id_b="PMC9901004",
    )
    assert adj_res["equivalent"] is False
    assert adj_res["condition_match"] is True
    assert adj_res["comparison_match"] is False
    assert adj_res["adjustment_match"] is False
    assert "adjusted_for" in adj_res["comparison_differing_fields"]
    assert "adjustment_mismatch" in adj_res["difference_reasons"]

    # 6. map_aliases.yaml pairs on invented read_entry fixtures (same-paper vs cross-paper per_paper isolation)
    unres_chem = {"action": "treatment", "entity": {"kind": "chemical", "label": "SYNTH_UNRES_DRUG"}}
    mda_claim = _claim(
        "c1",
        unres_chem,
        "decreases",
        {"kind": "measured_outcome", "label": "malondialdehyde content"},
        "decrease",
        comparison=comp_two,
        asserted_strength="causal",
    )
    mda_dir = _write_v04_paper(
        tmp_path / "entry_mda",
        "PMC9901005",
        contexts=[_ctx("ctx1")],
        experiments=[_exp("e1", variable={**unres_chem, "delivery": {"mode": "in_culture"}})],
        claims=[mda_claim],
    )
    assert validate_entry(mda_dir, REPO_ROOT, reg=reg) == []
    e_mda = read_entry(mda_dir, reg, REPO_ROOT)
    item_mda = e_mda["claims"][0]
    mda_syn = copy.deepcopy(item_mda["normal"])
    mda_syn["object"] = {"kind": "measured_outcome", "label": "MDA levels"}
    ctx_mda = e_mda["contexts"][mda_syn["context_id"]]
    mdl_mda = e_mda["models"].get(ctx_mda.get("model_id"))

    mda_same_strict = explain_claim_equivalence(
        item_mda, mda_syn, reg=reg, repo_root=REPO_ROOT,
        entry_a=e_mda, context_b=ctx_mda, model_b=mdl_mda, paper_id_b="PMC9901005",
    )
    assert mda_same_strict["equivalent"] is False
    assert "object_node" in mda_same_strict["endpoint_differences"]
    mda_same_alias = explain_claim_equivalence(
        item_mda, mda_syn, job="exploration", reg=reg, repo_root=REPO_ROOT, use_aliases=True,
        entry_a=e_mda, context_b=ctx_mda, model_b=mdl_mda, paper_id_b="PMC9901005",
    )
    assert mda_same_alias["equivalent"] is True
    assert mda_same_alias["matched_via_alias"] is True
    mda_cross_alias = explain_claim_equivalence(
        item_mda, mda_syn, job="exploration", reg=reg, repo_root=REPO_ROOT, use_aliases=True,
        entry_a=e_mda, context_b=ctx_mda, model_b=mdl_mda, paper_id_b="PMC9901006",
    )
    assert mda_cross_alias["equivalent"] is False
    assert mda_cross_alias["blocked_by_per_paper_isolation"] is True
    assert "object_node" not in mda_cross_alias["endpoint_differences"]

    os_syn = copy.deepcopy(item_surv["normal"])
    os_syn["object"] = {"kind": "measured_outcome", "label": "overall survival (OS)"}
    ctx_surv = ent["contexts"][os_syn["context_id"]]
    os_strict = explain_claim_equivalence(
        item_surv, os_syn, reg=reg, repo_root=REPO_ROOT, use_aliases=False,
        entry_a=ent, context_b=ctx_surv, paper_id_b="PMC9901007",
    )
    assert os_strict["equivalent"] is False
    os_alias = explain_claim_equivalence(
        item_surv, os_syn, job="exploration", reg=reg, repo_root=REPO_ROOT, use_aliases=True,
        entry_a=ent, context_b=ctx_surv, paper_id_b="PMC9901007",
    )
    assert os_alias["equivalent"] is True
    assert os_alias["matched_via_alias"] is True
    assert os_alias["would_form_edge"] is True


# ---------------------------------------------------------------- 2. Independence & edge promotion


def test_cross_paper_independence_vs_same_dataset_isolation(tmp_path: Path, reg: Registry) -> None:
    subj = {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"}
    obj = {"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"}
    comp = {"type": "two_group", "comparator": {"label": "healthy donors"}}
    ctx = [_ctx("ctx1", disease_state={"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"})]

    # A. Distinct dataset IDs -> independent ("different_datasets"), status == "edge"
    row_a, row_b, cm_diff = _compile_pair(
        tmp_path / "diff_ds",
        reg,
        paper_a={
            "paper_id": "PMC9911001",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE111001")],
            "claims": [_claim("c1", subj, "differs_between", obj, "increase", comparison=comp)],
        },
        paper_b={
            "paper_id": "PMC9911002",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE222002")],
            "claims": [_claim("c1", subj, "differs_between", obj, "increase", comparison=comp)],
        },
    )
    ev_diff = explain_claim_equivalence(row_a, row_b, reg=reg, repo_root=REPO_ROOT)
    assert ev_diff["equivalent"] is True
    assert ev_diff["independent"] is True
    assert ev_diff["independence_rule"] == "different_datasets"
    assert ev_diff["would_form_edge"] is True
    assert ev_diff["projected_status"] == "edge"
    assert len(cm_diff["links"]) == 1
    assert cm_diff["links"][0]["status"] == "edge"
    assert cm_diff["links"][0]["independence_rule"] == "different_datasets"

    # B. Same dataset ID (case-insensitive) -> NOT independent ("same_dataset"), status == "claim"
    row_c, row_d, cm_same = _compile_pair(
        tmp_path / "same_ds",
        reg,
        paper_a={
            "paper_id": "PMC9911003",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE99999")],
            "claims": [_claim("c1", subj, "differs_between", obj, "increase", comparison=comp)],
        },
        paper_b={
            "paper_id": "PMC9911004",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="gse99999")],
            "claims": [_claim("c1", subj, "differs_between", obj, "increase", comparison=comp)],
        },
    )
    ev_same = explain_claim_equivalence(row_c, row_d, reg=reg, repo_root=REPO_ROOT)
    assert ev_same["equivalent"] is True
    assert ev_same["same_paper"] is False
    assert ev_same["independent"] is False
    assert ev_same["independence_rule"] is None
    assert ev_same["independence_reason"] == "same_dataset"
    assert ev_same["shared_datasets"] == ["gse99999"]
    assert ev_same["would_form_edge"] is False
    assert ev_same["projected_status"] == "claim"
    assert "same_dataset" in ev_same["difference_reasons"]
    assert len(cm_same["links"]) == 1
    assert cm_same["links"][0]["status"] == "claim"

    # C. Entry-level dataset leak: backing experiment has no dataset_id, but another experiment in entry names GSE77777
    row_e, row_f, cm_leak = _compile_pair(
        tmp_path / "leak_ds",
        reg,
        paper_a={
            "paper_id": "PMC9911005",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id=None), _exp("e2", dataset_id="GSE77777")],
            "claims": [_claim("c1", subj, "differs_between", obj, "increase", backed_by=["e1"], comparison=comp)],
        },
        paper_b={
            "paper_id": "PMC9911006",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE77777")],
            "claims": [_claim("c1", subj, "differs_between", obj, "increase", backed_by=["e1"], comparison=comp)],
        },
    )
    ev_leak = explain_claim_equivalence(row_e, row_f, reg=reg, repo_root=REPO_ROOT)
    assert ev_leak["independent"] is False
    assert ev_leak["independence_reason"] == "same_dataset"
    assert ev_leak["shared_datasets"] == ["gse77777"]
    assert ev_leak["projected_status"] == "claim"
    assert cm_leak["links"][0]["status"] == "claim"

    # D. No dataset IDs on either paper -> independent via different_paper_ids, status == "edge"
    row_g, row_h, cm_pids = _compile_pair(
        tmp_path / "diff_pids",
        reg,
        paper_a={
            "paper_id": "PMC9911007",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id=None)],
            "claims": [_claim("c1", subj, "differs_between", obj, "increase", comparison=comp)],
        },
        paper_b={
            "paper_id": "PMC9911008",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id=None)],
            "claims": [_claim("c1", subj, "differs_between", obj, "increase", comparison=comp)],
        },
    )
    ev_pids = explain_claim_equivalence(row_g, row_h, reg=reg, repo_root=REPO_ROOT)
    assert ev_pids["independent"] is True
    assert ev_pids["independence_rule"] == "different_paper_ids"
    assert ev_pids["would_form_edge"] is True
    assert cm_pids["links"][0]["status"] == "edge"


# ---------------------------------------------------------------- 3. Association symmetry vs directed causal


def test_association_symmetry_vs_directed_causal_and_binds(tmp_path: Path, reg: Registry) -> None:
    gene_x = {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"}
    gene_y = {"kind": "gene", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"}
    ctx = [_ctx("ctx1")]

    # Symmetric: positively_associated_with (continuous) X <-> Y == Y <-> X
    r_xy, r_yx, cm_pos = _compile_pair(
        tmp_path / "sym_pos",
        reg,
        paper_a={
            "paper_id": "PMC9912001",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE10001")],
            "claims": [_claim("c1", gene_x, "positively_associated_with", gene_y, "increase", comparison={"type": "continuous"})],
        },
        paper_b={
            "paper_id": "PMC9912002",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE10002")],
            "claims": [_claim("c1", gene_y, "positively_associated_with", gene_x, "increase", comparison={"type": "continuous"})],
        },
    )
    ev_pos = explain_claim_equivalence(r_xy, r_yx, reg=reg, repo_root=REPO_ROOT)
    assert ev_pos["equivalent"] is True
    assert ev_pos["directed"] is False
    assert ev_pos["would_form_edge"] is True
    assert len(cm_pos["links"]) == 1
    assert cm_pos["links"][0]["status"] == "edge"

    # Raw normalized claim dicts before alphabetical reordering verify orientation == "swapped_symmetric"
    raw_a = {"subject": gene_x, "predicate": "associated_with", "object": gene_y, "direction": "not_stated", "context_id": "ctx1"}
    raw_b = {"subject": gene_y, "predicate": "associated_with", "object": gene_x, "direction": "not_stated", "context_id": "ctx1"}
    ev_raw_sym = explain_claim_equivalence(raw_a, raw_b, reg=reg, repo_root=REPO_ROOT, paper_id_a="PMC1", paper_id_b="PMC2")
    assert ev_raw_sym["equivalent"] is True
    assert ev_raw_sym["orientation"] == "swapped_symmetric"
    assert "symmetric_association_swapped" in ev_raw_sym["equivalence_reasons"]
    assert association_key({**raw_a, "predicate": "associated_with"}) == association_key({**raw_b, "predicate": "associated_with"})

    # Directed causal: perturbation(X) increases Y != perturbation(Y) increases X
    pert_x = {"action": "overexpression", "entity": gene_x}
    pert_y = {"action": "overexpression", "entity": gene_y}
    var_x = {**pert_x, "delivery": {"mode": "in_culture"}}
    var_y = {**pert_y, "delivery": {"mode": "in_culture"}}
    comp_vec = {"type": "two_group", "comparator": {"label": "empty vector"}}
    c_inc_1, c_inc_2, cm_inc = _compile_pair(
        tmp_path / "dir_inc",
        reg,
        paper_a={
            "paper_id": "PMC9912003",
            "contexts": ctx,
            "experiments": [_exp("e1", design="controlled_laboratory_experiment", variable=var_x, dataset_id="GSE10003")],
            "claims": [_claim("c1", pert_x, "increases", gene_y, "increase", comparison=comp_vec, asserted_strength="causal")],
        },
        paper_b={
            "paper_id": "PMC9912004",
            "contexts": ctx,
            "experiments": [_exp("e1", design="controlled_laboratory_experiment", variable=var_y, dataset_id="GSE10004")],
            "claims": [_claim("c1", pert_y, "increases", gene_x, "increase", comparison=comp_vec, asserted_strength="causal")],
        },
    )
    ev_inc = explain_claim_equivalence(c_inc_1, c_inc_2, reg=reg, repo_root=REPO_ROOT)
    assert ev_inc["equivalent"] is False
    assert ev_inc["directed"] is True
    assert ev_inc["would_form_edge"] is False
    assert len(cm_inc["links"]) == 2
    assert all(lk["status"] == "claim" for lk in cm_inc["links"])

    # Directed bare-entity predicate (binds): X -> Y != Y -> X
    raw_bind_1 = {"subject": gene_x, "predicate": "binds", "object": gene_y, "direction": "present", "context_id": "ctx1"}
    raw_bind_2 = {"subject": gene_y, "predicate": "binds", "object": gene_x, "direction": "present", "context_id": "ctx1"}
    ev_bind = explain_claim_equivalence(raw_bind_1, raw_bind_2, reg=reg, repo_root=REPO_ROOT, paper_id_a="PMC1", paper_id_b="PMC2")
    assert ev_bind["equivalent"] is False
    assert ev_bind["directed"] is True
    assert ev_bind["orientation"] == "swapped_directed_mismatch"
    assert "directed_endpoint_order_mismatch" in ev_bind["difference_reasons"]


# ---------------------------------------------------------------- 4. Canonical IDs, aliases, and per_paper isolation


def test_canonical_id_synonym_aliases_and_per_paper_isolation(tmp_path: Path, reg: Registry) -> None:
    ctx = [_ctx("ctx1")]

    # A. Canonical ID with different synonym labels unifies in strict mode
    r_id1, r_id2, cm_id = _compile_pair(
        tmp_path / "canon_id",
        reg,
        paper_a={
            "paper_id": "PMC9913001",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE20001")],
            "claims": [_claim("c1", {"kind": "gene", "id": TSC2_HS, "label": "TSC2"}, "positively_associated_with",
                              {"kind": "gene", "id": TSC1_HS, "label": "TSC1"}, "increase", comparison={"type": "continuous"})],
        },
        paper_b={
            "paper_id": "PMC9913002",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE20002")],
            "claims": [_claim("c1", {"kind": "gene", "id": TSC2_HS, "label": "tuberin"}, "positively_associated_with",
                              {"kind": "gene", "id": TSC1_HS, "label": "hamartin"}, "increase", comparison={"type": "continuous"})],
        },
    )
    ev_id = explain_claim_equivalence(r_id1, r_id2, reg=reg, repo_root=REPO_ROOT)
    assert ev_id["equivalent"] is True
    assert ev_id["would_form_edge"] is True
    assert cm_id["links"][0]["status"] == "edge"

    # B. Registry xref ID alias (HGNC:12363 -> ENSG00000103197) unifies when use_aliases=True
    hgnc_claim = {
        "subject": {"kind": "gene", "id": "HGNC:12363", "label": "TSC2"},
        "predicate": "positively_associated_with",
        "object": {"kind": "gene", "id": TSC1_HS, "label": "TSC1"},
        "direction": "increase",
        "comparison": {"type": "continuous"},
        "context_id": "ctx1",
    }
    ensg_claim = {
        "subject": {"kind": "gene", "id": TSC2_HS, "label": "TSC2"},
        "predicate": "positively_associated_with",
        "object": {"kind": "gene", "id": TSC1_HS, "label": "TSC1"},
        "direction": "increase",
        "comparison": {"type": "continuous"},
        "context_id": "ctx1",
    }
    assert claims_equivalent(hgnc_claim, ensg_claim, reg=reg, repo_root=REPO_ROOT, paper_id_a="PMC1", paper_id_b="PMC2") is False
    ev_xref = explain_claim_equivalence(
        hgnc_claim, ensg_claim, job="exploration", reg=reg, repo_root=REPO_ROOT, use_aliases=True, paper_id_a="PMC1", paper_id_b="PMC2"
    )
    assert ev_xref["equivalent"] is True
    assert ev_xref["matched_via_alias"] is True

    # C. map_aliases.yaml surface aliases unify when use_aliases=True, while short/blocklisted tokens do NOT
    c_os_1 = {
        "subject": {"kind": "rna", "id": FBXL8_HS, "label": "FBXL8"},
        "predicate": "negatively_associated_with",
        "object": {"kind": "measured_outcome", "label": "overall survival"},
        "direction": "decrease",
        "comparison": {"type": "survival"},
        "context_id": "ctx1",
    }
    c_os_2 = {**c_os_1, "object": {"kind": "measured_outcome", "label": "overall survival (OS)"}}
    c_os_short = {**c_os_1, "object": {"kind": "measured_outcome", "label": "OS"}}
    assert claims_equivalent(c_os_1, c_os_2, reg=reg, repo_root=REPO_ROOT, use_aliases=False, paper_id_a="PMC1", paper_id_b="PMC2") is False
    ev_os_alias = explain_claim_equivalence(
        c_os_1, c_os_2, job="exploration", reg=reg, repo_root=REPO_ROOT, use_aliases=True, paper_id_a="PMC1", paper_id_b="PMC2"
    )
    assert ev_os_alias["equivalent"] is True
    assert ev_os_alias["matched_via_alias"] is True
    assert claims_equivalent(c_os_1, c_os_short, job="exploration", reg=reg, repo_root=REPO_ROOT, use_aliases=True, paper_id_a="PMC1", paper_id_b="PMC2") is False

    # D. Unresolved ID_KINDS and `other` stay per_paper isolated in both strict and alias modes
    r_unres_1, r_unres_2, cm_unres = _compile_pair(
        tmp_path / "per_paper",
        reg,
        paper_a={
            "paper_id": "PMC9913003",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE20003")],
            "claims": [_claim("c1", {"kind": "gene", "label": "NOVEL_SHARED_LABEL"}, "positively_associated_with",
                              {"kind": "measured_outcome", "label": "overall survival"}, "increase", comparison={"type": "continuous"})],
        },
        paper_b={
            "paper_id": "PMC9913004",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE20004")],
            "claims": [_claim("c1", {"kind": "gene", "label": "NOVEL_SHARED_LABEL"}, "positively_associated_with",
                              {"kind": "measured_outcome", "label": "overall survival"}, "increase", comparison={"type": "continuous"})],
        },
    )
    for job_name, use_al in (("replication", False), ("exploration", True)):
        ev_pp = explain_claim_equivalence(r_unres_1, r_unres_2, job=job_name, reg=reg, repo_root=REPO_ROOT, use_aliases=use_al)
        assert ev_pp["equivalent"] is False
        assert ev_pp["blocked_by_per_paper_isolation"] is True
        assert "per_paper_unresolved_entity_isolation" in ev_pp["difference_reasons"]
        assert ev_pp["subject_node_a"].startswith("PMC9913003:")
        assert ev_pp["subject_node_b"].startswith("PMC9913004:")
    assert len(cm_unres["links"]) == 2
    assert all(lk["status"] == "claim" for lk in cm_unres["links"])

    # Unresolved `other` and unknown registry IDs also isolate per paper
    other_a = {"subject": {"kind": "other", "label": "high-risk group"}, "predicate": "associated_with",
               "object": {"kind": "measured_outcome", "label": "overall survival"}, "direction": "not_stated", "context_id": "ctx1"}
    other_b = copy.deepcopy(other_a)
    ev_other = explain_claim_equivalence(other_a, other_b, job="exploration", reg=reg, repo_root=REPO_ROOT, use_aliases=True, paper_id_a="PMC1", paper_id_b="PMC2")
    assert ev_other["equivalent"] is False
    assert ev_other["blocked_by_per_paper_isolation"] is True


# ---------------------------------------------------------------- 5. Context, comparison, adjustment, dose, and open questions


def test_context_and_comparison_non_equivalence(tmp_path: Path, reg: Registry) -> None:
    gene_a = {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"}
    outcome = {"kind": "measured_outcome", "label": "overall survival"}

    # A. Different species (NCBITaxon:9606 vs NCBITaxon:10090)
    c_human = {"subject": gene_a, "predicate": "negatively_associated_with", "object": outcome,
               "direction": "decrease", "comparison": {"type": "survival"}}
    ev_sp = explain_claim_equivalence(
        c_human,
        c_human,
        reg=reg,
        repo_root=REPO_ROOT,
        context_a=_ctx("c1", taxon=HUMAN),
        context_b=_ctx("c1", taxon=MOUSE),
        paper_id_a="PMC1",
        paper_id_b="PMC2",
    )
    assert ev_sp["equivalent"] is False
    assert ev_sp["species_match"] is False
    assert ev_sp["context_match"] is False
    assert "taxon" in ev_sp["context_differing_fields"]
    assert "species_mismatch" in ev_sp["difference_reasons"]

    # B. Different disease_state
    ev_dis = explain_claim_equivalence(
        c_human,
        c_human,
        reg=reg,
        repo_root=REPO_ROOT,
        context_a=_ctx("c1", disease_state={"kind": "disease", "id": SYNTH_DISEASE, "label": "A"}),
        context_b=_ctx("c1", disease_state={"kind": "disease", "id": SYNTH_DISEASE_ALT, "label": "B"}),
        paper_id_a="PMC1",
        paper_id_b="PMC2",
    )
    assert ev_dis["equivalent"] is False
    assert ev_dis["species_match"] is True
    assert ev_dis["disease_match"] is False
    assert "disease" in ev_dis["context_differing_fields"]
    assert "disease_mismatch" in ev_dis["difference_reasons"]

    # C. Unadjusted vs adjusted_for survival models (PMC10288377 mGPS pattern)
    mgps = {"kind": "measured_outcome", "label": "modified Glasgow Prognostic Score"}
    unadj_surv = {
        "subject": mgps,
        "predicate": "negatively_associated_with",
        "object": outcome,
        "direction": "decrease",
        "comparison": {"type": "survival", "comparator": {"label": "mGPS 0"}},
    }
    adj_surv_1 = {
        **unadj_surv,
        "comparison": {
            "type": "survival",
            "comparator": {"label": "mGPS 0"},
            "adjusted_for": [{"label": "age"}, {"label": "TNM stage"}, {"label": "ECOG performance status"}],
        },
    }
    adj_surv_2 = {
        **unadj_surv,
        "comparison": {
            "type": "survival",
            "comparator": {"label": "mGPS 0"},
            "adjusted_for": [{"label": "ECOG performance status"}, {"label": "age"}, {"label": "TNM stage"}],
        },
    }
    ctx_surv = _ctx("c1", disease_state={"kind": "disease", "id": SYNTH_DISEASE, "label": "A"})
    ev_adj = explain_claim_equivalence(
        unadj_surv, adj_surv_1, reg=reg, repo_root=REPO_ROOT,
        context_a=ctx_surv, context_b=ctx_surv, paper_id_a="PMC10288377", paper_id_b="PMC9999001",
    )
    assert ev_adj["equivalent"] is False
    assert ev_adj["endpoint_match"] is True
    assert ev_adj["context_match"] is True
    assert ev_adj["comparison_match"] is False
    assert ev_adj["adjustment_match"] is False
    assert "adjusted_for" in ev_adj["comparison_differing_fields"]
    assert "adjustment_mismatch" in ev_adj["difference_reasons"]

    # Covariate order in adjusted_for is treated as a set
    ev_adj_order = explain_claim_equivalence(
        adj_surv_1, adj_surv_2, reg=reg, repo_root=REPO_ROOT,
        context_a=ctx_surv, context_b=ctx_surv, paper_id_a="PMC10288377", paper_id_b="PMC9999001",
    )
    assert ev_adj_order["equivalent"] is True
    assert ev_adj_order["adjustment_match"] is True
    assert ev_adj_order["comparison_match"] is True
    assert ev_adj_order["would_form_edge"] is True

    # D. Different perturbation actions (treatment vs knockout) and different doses
    chem = {"kind": "chemical", "id": "CHEBI:9168", "label": "rapamycin"}
    p_treat_10 = {"action": "treatment", "entity": chem, "dose": {"value": 10, "unit": "nM"}}
    p_treat_100 = {"action": "treatment", "entity": chem, "dose": {"value": 100, "unit": "nM"}}
    p_ko_gene = {"action": "knockout", "entity": gene_a}
    p_treat_gene = {"action": "treatment", "entity": gene_a}
    c_t10 = {"subject": p_treat_10, "predicate": "decreases", "object": outcome, "direction": "decrease"}
    c_t100 = {"subject": p_treat_100, "predicate": "decreases", "object": outcome, "direction": "decrease"}
    c_ko = {"subject": p_ko_gene, "predicate": "decreases", "object": outcome, "direction": "decrease"}
    c_tg = {"subject": p_treat_gene, "predicate": "decreases", "object": outcome, "direction": "decrease"}

    ev_dose = explain_claim_equivalence(c_t10, c_t100, reg=reg, repo_root=REPO_ROOT, context_a=ctx_surv, context_b=ctx_surv, paper_id_a="P1", paper_id_b="P2")
    assert ev_dose["equivalent"] is False
    assert "subject_dose" in ev_dose["endpoint_differences"]

    ev_act = explain_claim_equivalence(c_ko, c_tg, reg=reg, repo_root=REPO_ROOT, context_a=ctx_surv, context_b=ctx_surv, paper_id_a="P1", paper_id_b="P2")
    assert ev_act["equivalent"] is False
    assert "subject_action" in ev_act["endpoint_differences"]

    # E. Conditions mismatch vs reordered conditions match
    cond_1 = {"role": "only_in", "entity": {"kind": "cell_type", "label": "CD8+ T cells"}}
    cond_2 = {"role": "with", "entity": {"kind": "chemical", "id": "CHEBI:9168", "label": "rapamycin"}}
    c_cond_a = {**c_t10, "conditions": [cond_1, cond_2]}
    c_cond_b = {**c_t10, "conditions": [cond_2, cond_1]}
    ev_cond_diff = explain_claim_equivalence(c_t10, c_cond_a, reg=reg, repo_root=REPO_ROOT, context_a=ctx_surv, context_b=ctx_surv, paper_id_a="P1", paper_id_b="P2")
    assert ev_cond_diff["equivalent"] is False
    assert ev_cond_diff["condition_match"] is False
    ev_cond_same = explain_claim_equivalence(c_cond_a, c_cond_b, reg=reg, repo_root=REPO_ROOT, context_a=ctx_surv, context_b=ctx_surv, paper_id_a="P1", paper_id_b="P2")
    assert ev_cond_same["equivalent"] is True
    assert ev_cond_same["condition_match"] is True


def test_open_questions_and_direction_disagreement_never_form_edges(tmp_path: Path, reg: Registry) -> None:
    gene_a = {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"}
    disease = {"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"}
    ctx = [_ctx("ctx1", disease_state=disease)]

    # A. Two cross-paper open_question claims never promote to "edge"
    oq_a, oq_b, cm_oq = _compile_pair(
        tmp_path / "open_q",
        reg,
        paper_a={
            "paper_id": "PMC9914001",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE30001")],
            "claims": [_claim("c1", gene_a, "increases", disease, "not_stated",
                              claim_type="open_question", asserted_strength="causal", author_certainty="speculated")],
        },
        paper_b={
            "paper_id": "PMC9914002",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE30002")],
            "claims": [_claim("c1", gene_a, "increases", disease, "not_stated",
                              claim_type="open_question", asserted_strength="causal", author_certainty="speculated")],
        },
    )
    ev_oq = explain_claim_equivalence(oq_a, oq_b, reg=reg, repo_root=REPO_ROOT)
    assert ev_oq["equivalent"] is True
    assert ev_oq["independent"] is True
    assert ev_oq["has_open_question"] is True
    assert ev_oq["both_findings"] is False
    assert "open_question_excluded" in ev_oq["difference_reasons"]
    assert ev_oq["would_form_edge"] is False
    assert ev_oq["projected_status"] == "claim"
    assert cm_oq["links"][0]["status"] == "claim"

    # B. Direction disagreement: increase vs decrease -> directions_agree == False, not edge
    pert = {"action": "knockout", "entity": gene_a}
    var_pert = {**pert, "delivery": {"mode": "germline"}}
    comp = {"type": "two_group", "comparator": {"label": "wild-type"}}
    d_inc, d_dec, cm_dir = _compile_pair(
        tmp_path / "dir_disagree",
        reg,
        paper_a={
            "paper_id": "PMC9914003",
            "contexts": ctx,
            "experiments": [_exp("e1", design="controlled_laboratory_experiment", variable=var_pert, dataset_id="GSE30003")],
            "claims": [_claim("c1", pert, "increases", disease, "increase", comparison=comp, asserted_strength="causal")],
        },
        paper_b={
            "paper_id": "PMC9914004",
            "contexts": ctx,
            "experiments": [_exp("e1", design="controlled_laboratory_experiment", variable=var_pert, dataset_id="GSE30004")],
            "claims": [_claim("c1", pert, "decreases", disease, "decrease", comparison=comp, asserted_strength="causal")],
        },
    )
    ev_dir = explain_claim_equivalence(d_inc, d_dec, reg=reg, repo_root=REPO_ROOT)
    assert ev_dir["equivalent"] is True
    assert ev_dir["predicate_family_match"] is True
    assert ev_dir["independent"] is True
    assert ev_dir["directions_agree"] is False
    assert "direction_disagreement" in ev_dir["difference_reasons"]
    assert ev_dir["would_form_edge"] is False
    assert ev_dir["projected_status"] == "claim"
    assert cm_dir["links"][0]["directions_agree"] is False
    assert cm_dir["links"][0]["status"] == "claim"


def test_fail_loud_on_method_performance_and_incomplete_claims(reg: Registry) -> None:
    valid = {
        "subject": {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"},
        "predicate": "increases",
        "object": {"kind": "disease", "id": SYNTH_DISEASE, "label": "A"},
        "direction": "increase",
    }
    method_claim = {"claim_id": "m1", "claim_kind": "method_performance", "method": {"label": "ToolA"}}
    with pytest.raises(ValueError, match="method_performance"):
        explain_claim_equivalence(method_claim, valid, reg=reg, repo_root=REPO_ROOT)
    with pytest.raises(ValueError, match="missing required field"):
        explain_claim_equivalence({"subject": valid["subject"]}, valid, reg=reg, repo_root=REPO_ROOT)


# ---------------------------------------------------------------- 6. R2 adversarial probes (REPORT.md F1-F6)


def test_symmetric_link_key_matches_claims_map_with_qualifiers(tmp_path: Path, reg: Registry) -> None:
    # F1: higher-node_id endpoint (TSC1, ENSG00000165699) carries form qualifier; claims_map sorts by (node_id, end_key)
    tsc1_form = {"kind": "gene", "id": TSC1_HS, "label": "TSC1", "form": {"isoform": "alpha"}}
    tsc2_plain = {"kind": "gene", "id": TSC2_HS, "label": "TSC2"}
    ctx = [_ctx("ctx1")]
    comp = {"type": "continuous"}

    row_a, row_b, cm = _compile_pair(
        tmp_path / "sym_form_key",
        reg,
        paper_a={
            "paper_id": "PMC9921001",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE41001")],
            "claims": [_claim("c1", tsc1_form, "positively_associated_with", tsc2_plain, "increase", comparison=comp)],
        },
        paper_b={
            "paper_id": "PMC9921002",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE41002")],
            "claims": [_claim("c1", tsc2_plain, "positively_associated_with", tsc1_form, "increase", comparison=comp)],
        },
    )
    assert len(cm["links"]) == 1
    ev = explain_claim_equivalence(row_a, row_b, reg=reg, repo_root=REPO_ROOT)
    assert ev["equivalent"] is True
    assert ev["would_form_edge"] is True
    assert ev["link_key_a"] == cm["links"][0]["key"]
    assert ev["link_key_b"] == cm["links"][0]["key"]
    parsed_ends = json.loads(ev["link_key_a"])[1]
    assert json.loads(parsed_ends[0])["node"] == f"gene:{TSC2_HS}"
    assert json.loads(parsed_ends[1])["node"] == f"gene:{TSC1_HS}"


def test_nan_handling_in_claims_normalised_rows(reg: Registry) -> None:
    # F2: float('nan') across named_dataset_ids, dataset_ids, entry_dataset_ids, and paper_id
    base = {
        "claim_key": json.dumps([
            "positively_associated_with",
            [
                json.dumps({"id": TSC2_HS, "kind": "gene"}),
                json.dumps({"id": TSC1_HS, "kind": "gene"}),
            ],
            "ctx1",
            {"type": "continuous"},
            [],
        ], sort_keys=True),
        "subject_json": json.dumps({"kind": "gene", "id": TSC2_HS, "label": "TSC2"}),
        "object_json": json.dumps({"kind": "gene", "id": TSC1_HS, "label": "TSC1"}),
        "predicate": "positively_associated_with",
        "direction": "increase",
        "claim_type": float("nan"),
    }

    # Probe nan_in_row_dataset_fields: named_dataset_ids=float('nan') must not raise TypeError
    row_a = {
        **base,
        "paper_id": "PMC9922001",
        "dataset_ids": float("nan"),
        "named_dataset_ids": float("nan"),
        "entry_dataset_ids": float("nan"),
    }
    row_b = {
        **base,
        "paper_id": "PMC9922002",
        "dataset_ids": '["GSE100"]',
        "named_dataset_ids": '["GSE100"]',
        "entry_dataset_ids": '["GSE100"]',
    }
    ev_nan_ds = explain_claim_equivalence(row_a, row_b, reg=reg, repo_root=REPO_ROOT)
    assert ev_nan_ds["equivalent"] is True
    assert ev_nan_ds["claim_type_a"] is None
    assert ev_nan_ds["independent"] is True
    assert ev_nan_ds["independence_rule"] == "different_datasets"

    # Probe nan_in_dataset_ids_only: dataset_ids=nan with shared entry_dataset_ids must detect same_dataset
    row_c = {
        **base,
        "paper_id": "PMC9922003",
        "dataset_ids": float("nan"),
        "named_dataset_ids": "[]",
        "entry_dataset_ids": '["GSE99"]',
    }
    row_d = {
        **base,
        "paper_id": "PMC9922004",
        "dataset_ids": '["GSE99"]',
        "named_dataset_ids": '["GSE99"]',
        "entry_dataset_ids": '["GSE99"]',
    }
    ev_nan_only = explain_claim_equivalence(row_c, row_d, reg=reg, repo_root=REPO_ROOT)
    assert ev_nan_only["independent"] is False
    assert ev_nan_only["independence_reason"] == "same_dataset"
    assert ev_nan_only["shared_datasets"] == ["gse99"]
    assert ev_nan_only["would_form_edge"] is False

    # Probe nan_in_paper_id: paper_id=nan normalized to None -> missing_paper_id, never independent
    row_e = {**base, "paper_id": float("nan"), "dataset_ids": float("nan"), "named_dataset_ids": "[]", "entry_dataset_ids": "[]"}
    row_f = {**base, "paper_id": float("nan"), "dataset_ids": float("nan"), "named_dataset_ids": "[]", "entry_dataset_ids": "[]"}
    ev_nan_pid = explain_claim_equivalence(row_e, row_f, reg=reg, repo_root=REPO_ROOT)
    assert ev_nan_pid["paper_id_a"] is None
    assert ev_nan_pid["paper_id_b"] is None
    assert ev_nan_pid["same_paper"] is False
    assert ev_nan_pid["independent"] is False
    assert ev_nan_pid["independence_reason"] == "missing_paper_id"
    assert ev_nan_pid["would_form_edge"] is False

    # Invalid non-list dataset field fails loudly
    with pytest.raises(TypeError, match="named_dataset_ids"):
        explain_claim_equivalence({**row_a, "named_dataset_ids": 123}, row_b, reg=reg, repo_root=REPO_ROOT)


def test_combined_alias_and_gene_modality_flags(reg: Registry) -> None:
    # F3: rna(HGNC:12363) vs gene(ENSG00000103197) requires both alias reconciliation and modality unification
    c_rna_hgnc = {
        "subject": {"kind": "rna", "id": "HGNC:12363", "label": "TSC2"},
        "predicate": "positively_associated_with",
        "object": {"kind": "gene", "id": TSC1_HS, "label": "TSC1"},
        "direction": "increase",
        "comparison": {"type": "continuous"},
        "context_id": "ctx1",
    }
    c_gene_ensg = {
        "subject": {"kind": "gene", "id": TSC2_HS, "label": "TSC2"},
        "predicate": "positively_associated_with",
        "object": {"kind": "gene", "id": TSC1_HS, "label": "TSC1"},
        "direction": "increase",
        "comparison": {"type": "continuous"},
        "context_id": "ctx1",
    }
    ev_both = explain_claim_equivalence(
        c_rna_hgnc,
        c_gene_ensg,
        job="exploration",
        reg=reg,
        repo_root=REPO_ROOT,
        use_aliases=True,
        unify_gene_modalities=True,
        paper_id_a="PMC1",
        paper_id_b="PMC2",
    )
    assert ev_both["equivalent"] is True
    assert ev_both["matched_via_alias"] is True
    assert ev_both["matched_via_gene_modality"] is True
    assert "alias_reconciled" in ev_both["equivalence_reasons"]
    assert "gene_modality_unified" in ev_both["equivalence_reasons"]

    # When only alias is needed even though both flags are True
    c_gene_hgnc = {**c_rna_hgnc, "subject": {"kind": "gene", "id": "HGNC:12363", "label": "TSC2"}}
    ev_alias_only = explain_claim_equivalence(
        c_gene_hgnc,
        c_gene_ensg,
        job="exploration",
        reg=reg,
        repo_root=REPO_ROOT,
        use_aliases=True,
        unify_gene_modalities=True,
        paper_id_a="PMC1",
        paper_id_b="PMC2",
    )
    assert ev_alias_only["equivalent"] is True
    assert ev_alias_only["matched_via_alias"] is True
    assert ev_alias_only["matched_via_gene_modality"] is False

    # When only modality unification is needed even though both flags are True
    c_rna_ensg = {**c_rna_hgnc, "subject": {"kind": "rna", "id": TSC2_HS, "label": "TSC2"}}
    ev_mod_only = explain_claim_equivalence(
        c_rna_ensg,
        c_gene_ensg,
        job="exploration",
        reg=reg,
        repo_root=REPO_ROOT,
        use_aliases=True,
        unify_gene_modalities=True,
        paper_id_a="PMC1",
        paper_id_b="PMC2",
    )
    assert ev_mod_only["equivalent"] is True
    assert ev_mod_only["matched_via_alias"] is False
    assert ev_mod_only["matched_via_gene_modality"] is True


def test_int_vs_float_consistency_in_comparison_and_dose(reg: Registry) -> None:
    # F4: int 10 vs float 10.0 must be consistent across comparison_match, equivalent, and link_key_a == link_key_b
    chem = {"kind": "chemical", "id": "CHEBI:9168", "label": "rapamycin"}
    outcome = {"kind": "measured_outcome", "label": "overall survival"}
    ctx = _ctx("ctx1")

    c_comp_int = {
        "subject": {"action": "treatment", "entity": chem},
        "predicate": "increases",
        "object": outcome,
        "direction": "increase",
        "comparison": {"type": "two_group", "dose": {"value": 10, "unit": "nM"}, "comparator": {"label": "ctrl"}},
    }
    c_comp_float = copy.deepcopy(c_comp_int)
    c_comp_float["comparison"]["dose"]["value"] = 10.0
    ev_comp = explain_claim_equivalence(
        c_comp_int, c_comp_float, reg=reg, repo_root=REPO_ROOT, context_a=ctx, context_b=ctx, paper_id_a="P1", paper_id_b="P2"
    )
    assert ev_comp["comparison_match"] is False
    assert ev_comp["equivalent"] is False
    assert (ev_comp["link_key_a"] == ev_comp["link_key_b"]) is False
    assert ev_comp["comparison_match"] == (ev_comp["link_key_a"] == ev_comp["link_key_b"])
    assert ev_comp["comparison_differing_fields"] == ["dose"]
    assert "comparison_mismatch" in ev_comp["difference_reasons"]
    assert ev_comp["adjustment_match"] is True

    # Endpoint dose: 10 vs 10.0 also reports subject_dose cleanly
    c_dose_int = {
        "subject": {"action": "treatment", "entity": chem, "dose": {"value": 10, "unit": "nM"}},
        "predicate": "increases",
        "object": outcome,
        "direction": "increase",
        "comparison": {"type": "two_group", "comparator": {"label": "ctrl"}},
    }
    c_dose_float = copy.deepcopy(c_dose_int)
    c_dose_float["subject"]["dose"]["value"] = 10.0
    ev_dose = explain_claim_equivalence(
        c_dose_int, c_dose_float, reg=reg, repo_root=REPO_ROOT, context_a=ctx, context_b=ctx, paper_id_a="P1", paper_id_b="P2"
    )
    assert ev_dose["endpoint_match"] is False
    assert ev_dose["equivalent"] is False
    assert (ev_dose["link_key_a"] == ev_dose["link_key_b"]) is False
    assert ev_dose["endpoint_differences"] == ["subject_dose"]


def test_claim_thing_reg_none_rejects_unresolved_and_placeholders(reg: Registry) -> None:
    # F5: UNRESOLVED:*, PENDING:*, and placeholder IDs must stay unresolved/per-paper even when reg=None
    for raw_id in ("UNRESOLVED:TP53", "PENDING:123", "placeholder", "unknown_from_v0_1"):
        p = {"kind": "gene", "id": raw_id, "label": "TP53"}
        assert claim_thing(None, p) == claim_thing(reg, p)
        kind, key, label, has_id, per_paper = claim_thing(None, p)
        assert kind == "gene"
        assert key == raw_id
        assert label == "TP53"
        assert has_id is False
        assert per_paper is True

    c_unres = {
        "subject": {"kind": "gene", "id": "UNRESOLVED:TP53", "label": "TP53"},
        "predicate": "positively_associated_with",
        "object": {"kind": "measured_outcome", "label": "overall survival"},
        "direction": "increase",
        "comparison": {"type": "continuous"},
        "context_id": "ctx1",
    }
    ev_reg_none = explain_claim_equivalence(
        c_unres, c_unres, reg=None, repo_root=REPO_ROOT, paper_id_a="PMC1", paper_id_b="PMC2"
    )
    assert ev_reg_none["equivalent"] is False
    assert ev_reg_none["blocked_by_per_paper_isolation"] is True

    # F2: when reg=None, registry membership cannot be verified so IDs stay paper-scoped (same as unknown IDs with reg)
    assert claim_thing(None, {"kind": "gene", "id": TSC2_HS, "label": "TSC2"})[3:] == (False, True)
    assert claim_thing(None, {"kind": "gene", "id": "ENSG99999999999", "label": "x"})[3:] == (False, True)
    assert claim_thing(reg, {"kind": "gene", "id": "ENSG99999999999", "label": "x"})[3:] == (False, True)
    concept = {"kind": "pathway_or_process", "id": "CONCEPT:UNKNOWN_CONCEPT_XYZ", "label": "unknown concept"}
    assert claim_thing(reg, concept)[3:] == (False, True)
    assert claim_thing(None, concept)[3:] == (False, True)

    # gene_set with PENDING/UNRESOLVED ID stays per-paper (kills unresolved guard mutant e9)
    gs_pending = {"kind": "gene_set", "source": "MSigDB", "id": "PENDING:123", "label": "mystery set"}
    assert claim_thing(reg, gs_pending)[3:] == (False, True)
    gs_unres = {"kind": "gene_set", "source": "MSigDB", "id": "UNRESOLVED:set1", "label": "mystery set"}
    assert claim_thing(reg, gs_unres)[3:] == (False, True)


def test_empty_adjusted_for_and_unresolved_missing_paper_ids(reg: Registry) -> None:
    # F6a: adjusted_for: [] normalizes identically to omitted adjusted_for
    outcome = {"kind": "measured_outcome", "label": "overall survival"}
    mgps = {"kind": "measured_outcome", "label": "modified Glasgow Prognostic Score"}
    ctx = _ctx("ctx1")
    c_omitted = {
        "subject": mgps,
        "predicate": "negatively_associated_with",
        "object": outcome,
        "direction": "decrease",
        "comparison": {"type": "survival", "comparator": {"label": "mGPS 0"}},
    }
    c_empty_adj = {
        **c_omitted,
        "comparison": {"type": "survival", "comparator": {"label": "mGPS 0"}, "adjusted_for": []},
    }
    assert association_key({**c_omitted, "context_id": "ctx1"}) == association_key({**c_empty_adj, "context_id": "ctx1"})
    ev_adj = explain_claim_equivalence(
        c_omitted, c_empty_adj, reg=reg, repo_root=REPO_ROOT, context_a=ctx, context_b=ctx, paper_id_a="PMC1", paper_id_b="PMC2"
    )
    assert ev_adj["comparison_match"] is True
    assert ev_adj["adjustment_match"] is True
    assert ev_adj["comparison_differing_fields"] == []
    assert ev_adj["equivalent"] is True
    assert ev_adj["link_key_a"] == ev_adj["link_key_b"]
    assert "adjustment_mismatch" not in ev_adj["difference_reasons"]
    assert "comparison_mismatch" not in ev_adj["difference_reasons"]

    # F6b: unresolved per_paper entities without paper_id produce unprefixed structural match, never an edge
    raw_unres = {
        "subject": {"kind": "gene", "label": "NOVEL_MISSING_PID"},
        "predicate": "positively_associated_with",
        "object": outcome,
        "direction": "increase",
        "comparison": {"type": "continuous"},
        "context_id": "ctx1",
    }
    ev_no_pid = explain_claim_equivalence(raw_unres, raw_unres, reg=reg, repo_root=REPO_ROOT)
    assert ev_no_pid["subject_node_a"] == "gene:novel_missing_pid"
    assert ev_no_pid["subject_node_b"] == "gene:novel_missing_pid"
    assert ev_no_pid["equivalent"] is True
    assert ev_no_pid["same_paper"] is False
    assert ev_no_pid["independent"] is False
    assert ev_no_pid["independence_reason"] == "missing_paper_id"
    assert ev_no_pid["would_form_edge"] is False
    assert ev_no_pid["projected_status"] == "claim"


# ---------------------------------------------------------------- 7. Per-job semantics (B1), Probes 01/02, F3/F4/F6/F8


def test_job_validation_and_unify_gene_modalities_scoping(reg: Registry) -> None:
    assert set(CLAIM_EQUIVALENCE_JOBS) == {"replication", "within_entry", "blind_pass", "exploration"}
    c_prot = {
        "subject": {"kind": "protein", "id": TSC2_HS, "label": "TSC2"},
        "predicate": "positively_associated_with",
        "object": {"kind": "measured_outcome", "label": "cell size"},
        "direction": "increase",
        "comparison": {"type": "continuous"},
        "context_id": "ctx1",
    }
    c_rna = {**c_prot, "subject": {"kind": "rna", "id": TSC2_HS, "label": "TSC2"}}

    with pytest.raises(ValueError, match="unknown claim equivalence job"):
        explain_claim_equivalence(c_prot, c_rna, job="invalid_job", reg=reg, repo_root=REPO_ROOT)

    for forbidden_job in ("replication", "within_entry", "blind_pass"):
        with pytest.raises(ValueError, match="exploration"):
            explain_claim_equivalence(
                c_prot, c_rna, job=forbidden_job, unify_gene_modalities=True, reg=reg, repo_root=REPO_ROOT
            )
        with pytest.raises(ValueError, match="exploration"):
            claims_equivalent(
                c_prot, c_rna, job=forbidden_job, unify_gene_modalities=True, reg=reg, repo_root=REPO_ROOT
            )

    for forbidden_alias_job in ("replication", "blind_pass"):
        with pytest.raises(ValueError, match="use_aliases=True"):
            explain_claim_equivalence(
                c_prot, c_prot, job=forbidden_alias_job, use_aliases=True, reg=reg, repo_root=REPO_ROOT
            )

    ev = explain_claim_equivalence(
        c_prot, c_rna, job="exploration", unify_gene_modalities=True, reg=reg, repo_root=REPO_ROOT, paper_id_a="P1", paper_id_b="P2"
    )
    assert ev["job"] == "exploration"
    assert ev["equivalent"] is True
    assert ev["matched_via_gene_modality"] is True


def test_probe01_ptm_label_without_form_kept_apart_and_marked(tmp_path: Path, reg: Registry) -> None:
    siro = {"action": "treatment", "entity": {"kind": "chemical", "id": "CHEBI:9168", "label": "sirolimus"}}
    comp = {"type": "two_group", "comparator": {"label": "control"}}
    total = {"kind": "protein", "id": TSC2_HS, "label": "TSC2"}
    phospho_lbl = {"kind": "protein", "id": TSC2_HS, "label": "phospho-TSC2 (S939)"}
    site_paren_lbl = {"kind": "protein", "id": TSC2_HS, "label": "TSC2 (S939)"}
    site_res_lbl = {"kind": "protein", "id": TSC2_HS, "label": "TSC2 Ser939"}
    acetyl_lbl = {"kind": "protein", "id": TSC1_HS, "label": "acetylated TSC1"}
    ps6_lbl = {"kind": "protein", "id": TSC1_HS, "label": "pS6"}
    ctx = [_ctx("ctx1")]
    var_siro = {**siro, "delivery": {"mode": "in_culture"}}

    row_a, row_b, cm = _compile_pair(
        tmp_path / "ptm_label",
        reg,
        paper_a={
            "paper_id": "PMC9980001",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE81001", variable=var_siro)],
            "claims": [_claim("c1", siro, "decreases", total, "decrease", comparison=comp)],
        },
        paper_b={
            "paper_id": "PMC9980002",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE81002", variable=var_siro)],
            "claims": [_claim("c1", siro, "decreases", phospho_lbl, "decrease", comparison=comp)],
        },
    )
    ev = explain_claim_equivalence(row_a, row_b, reg=reg, repo_root=REPO_ROOT)
    assert ev["equivalent"] is False
    assert ev["would_form_edge"] is False
    assert "object_form" in ev["endpoint_differences"]
    assert len(cm["links"]) == 2
    assert all(lk["status"] == "claim" for lk in cm["links"])

    # Site-only labels (no phospho word / no p prefix) and perturbation-target PTM cues stay separated too (g4, g5)
    ev_site = explain_claim_equivalence(
        _claim("c1", siro, "decreases", total, "decrease", comparison=comp, context_id="ctx1"),
        _claim("c1", siro, "decreases", site_paren_lbl, "decrease", comparison=comp, context_id="ctx1"),
        reg=reg, repo_root=REPO_ROOT, paper_id_a="PMC1", paper_id_b="PMC2",
    )
    assert ev_site["equivalent"] is False
    assert "object_form" in ev_site["endpoint_differences"]

    pert_total = {"action": "treatment", "entity": total}
    pert_phospho = {"action": "treatment", "entity": {"kind": "protein", "id": TSC2_HS, "label": "phospho-TSC2"}}
    ev_pert = explain_claim_equivalence(
        _claim("c1", pert_total, "decreases", {"kind": "measured_outcome", "label": "cell size"}, "decrease", comparison=comp, context_id="ctx1"),
        _claim("c1", pert_phospho, "decreases", {"kind": "measured_outcome", "label": "cell size"}, "decrease", comparison=comp, context_id="ctx1"),
        reg=reg, repo_root=REPO_ROOT, paper_id_a="PMC1", paper_id_b="PMC2",
    )
    assert ev_pert["equivalent"] is False
    assert "subject_entity" in ev_pert["endpoint_differences"]

    # entry_marks flags PTM cues in labels without form (including site-only and perturbation targets),
    # while staying clean on legitimate aliases and total-protein names (w11, g5)
    root = tmp_path / "marks_ptm"
    p_dir = _write_v04_paper(
        root,
        "PMC9980003",
        contexts=ctx,
        experiments=[_exp("e1", variable=var_siro)],
        claims=[
            _claim("c1", siro, "decreases", phospho_lbl, "decrease", comparison=comp),
            _claim("c2", siro, "decreases", acetyl_lbl, "decrease", comparison=comp),
            _claim("c3", siro, "decreases", ps6_lbl, "decrease", comparison=comp),
            _claim("c4", siro, "decreases", {"kind": "gene", "id": "ENSG00000204531", "label": "OCT4"}, "decrease", comparison=comp),
            _claim("c5", siro, "decreases", {"kind": "gene", "id": TSC2_HS, "label": "p53-like TSC2"}, "decrease", comparison=comp),
            _claim("c6", siro, "decreases", site_paren_lbl, "decrease", comparison=comp),
            _claim("c7", siro, "decreases", site_res_lbl, "decrease", comparison=comp),
            _claim("c8", pert_phospho, "decreases", {"kind": "measured_outcome", "label": "cell size"}, "decrease", comparison=comp),
        ],
    )
    assert validate_entry(p_dir, REPO_ROOT, reg=reg) == []
    ent = read_entry(p_dir, reg, REPO_ROOT)
    entry_docs = {
        "paper": ent["paper"],
        "experiments": {"contexts": list(ent["contexts"].values()), "experiments": ent["experiments"]},
        "claims": {"claims": [c["stored"] for c in ent["claims"]]},
    }
    marks = [(cid, mk) for cid, mk, _ in entry_marks(entry_docs, REPO_ROOT, reg=reg)]
    for expected_cid in ("c1", "c2", "c3", "c6", "c7", "c8"):
        assert (expected_cid, "label_modification_without_form") in marks
    assert all(cid not in ("c4", "c5") for cid, _ in marks)


def test_n2_total_protein_names_not_split_in_replication_map(tmp_path: Path, reg: Registry) -> None:
    # Probe r2b: common total-protein names sharing an Ensembl ID with their gene symbol must merge into 1 edge.
    pairs = [
        ("ABCB1", "P-glycoprotein"),
        ("SELP", "P-selectin"),
        ("CDH3", "P-cadherin"),
        ("RB1", "pRb"),
        ("VHL", "pVHL"),
        ("PIGR", "pIgR"),
        ("MECP2", "methyl-CpG binding protein 2"),
        ("USP7", "ubiquitin-specific protease 7"),
        ("ACACA", "acetyl-CoA carboxylase 1"),
        ("S100B", "S100"),
    ]
    siro = {"action": "treatment", "entity": {"kind": "chemical", "id": "CHEBI:9168", "label": "sirolimus"}}
    comp = {"type": "two_group", "comparator": {"label": "control"}}
    ctx = [_ctx("ctx1")]
    var_siro = {**siro, "delivery": {"mode": "in_culture"}}

    assert label_modification_cue("ribosomal protein S6") is None
    assert label_modification_cue("p53-like TSC2") is None
    assert label_modification_cue("Akt1 Ser473") == "Ser473"
    assert label_modification_cue("Akt1 (Ser473)") is not None
    assert label_modification_cue("Akt1 (Thr308/Ser473)") is not None
    assert label_modification_cue("pThr308") == "pThr308"
    assert "Ser473" in (label_modification_cue("p-Ser473") or "")
    assert label_modification_cue("cleaved caspase-3") == "cleaved"
    assert label_modification_cue("Phospho-ERK") is not None
    assert label_modification_cue("Phospho-S6") is not None

    for idx, (sym, alias) in enumerate(pairs):
        ids = _resolve_gene_label_ids(reg, sym, HUMAN)
        assert len(ids) == 1, sym
        assert label_modification_cue(alias, term=reg.get(ids[0])) is None, alias
        _, _, cm = _compile_pair(
            tmp_path / f"r2b_{idx}",
            reg,
            paper_a={
                "paper_id": f"PMC9961{idx:03d}",
                "contexts": ctx,
                "experiments": [_exp("e1", dataset_id=f"GSE91{idx:03d}1", variable=var_siro)],
                "claims": [_claim("c1", siro, "decreases", {"kind": "protein", "id": ids[0], "label": sym}, "decrease", comparison=comp)],
            },
            paper_b={
                "paper_id": f"PMC9962{idx:03d}",
                "contexts": ctx,
                "experiments": [_exp("e1", dataset_id=f"GSE91{idx:03d}2", variable=var_siro)],
                "claims": [_claim("c1", siro, "decreases", {"kind": "protein", "id": ids[0], "label": alias}, "decrease", comparison=comp)],
            },
        )
        assert len(cm["links"]) == 1, f"{sym} vs {alias} split into {len(cm['links'])} links"
        assert cm["links"][0]["status"] == "edge"


def test_probe02_within_entry_label_lookup_and_entry_marks(tmp_path: Path, reg: Registry) -> None:
    root = tmp_path / "within_oct4"
    cont = {"type": "continuous"}
    tsc1 = {"kind": "gene", "id": TSC1_HS, "label": "TSC1"}
    oct4_id = {"kind": "gene", "id": "ENSG00000204531", "label": "OCT4"}
    oct4_lbl = {"kind": "gene", "label": "OCT4"}
    pou5f1_lbl = {"kind": "gene", "label": "POU5F1"}

    p_dir = _write_v04_paper(
        root,
        "PMC9980010",
        contexts=[_ctx("ctx1", taxon=HUMAN)],
        experiments=[_exp("e1")],
        claims=[
            _claim("c1", oct4_id, "positively_associated_with", tsc1, "increase", comparison=cont),
            _claim("c2", oct4_lbl, "positively_associated_with", tsc1, "increase", comparison=cont),
            _claim("c3", pou5f1_lbl, "positively_associated_with", tsc1, "increase", comparison=cont),
        ],
    )
    assert validate_entry(p_dir, REPO_ROOT, reg=reg) == []
    rows, years, left_out = claims_map_input(root, reg)
    by = {r["claim_id"]: r for r in rows}

    # Replication job keeps ID-resolved and label-only endpoints strictly apart, while flagging possible_duplicate
    ev_rep = explain_claim_equivalence(by["PMC9980010.c1"], by["PMC9980010.c2"], reg=reg, repo_root=REPO_ROOT)
    assert ev_rep["equivalent"] is False
    assert ev_rep["possible_duplicate"] is True
    assert ev_rep["matched_via_registry_label"] is True
    cm = claims_map(rows, years, left_out, reg)
    assert len(cm["links"]) == 3

    # within_entry job resolves label-only gene symbols (respecting taxon) cleanly
    ev_we_mixed = explain_claim_equivalence(
        by["PMC9980010.c1"], by["PMC9980010.c2"], job="within_entry", reg=reg, repo_root=REPO_ROOT
    )
    assert ev_we_mixed["equivalent"] is True
    assert ev_we_mixed["possible_duplicate"] is True
    assert ev_we_mixed["matched_via_registry_label"] is True

    ev_we_syns = explain_claim_equivalence(
        by["PMC9980010.c2"], by["PMC9980010.c3"], job="within_entry", reg=reg, repo_root=REPO_ROOT
    )
    assert ev_we_syns["equivalent"] is True
    assert ev_we_syns["possible_duplicate"] is True

    # entry_marks lists possible duplicates for all three while staying silent on legitimate ID-bearing synonyms,
    # even when called with reg=None (the check-paper call path, killing w8), and names the resolved gene (N6).
    ent = read_entry(p_dir, reg, REPO_ROOT)
    entry_docs = {
        "paper": ent["paper"],
        "experiments": {"contexts": list(ent["contexts"].values()), "experiments": ent["experiments"]},
        "claims": {"claims": [c["stored"] for c in ent["claims"]]},
    }
    raw_marks = entry_marks(entry_docs, REPO_ROOT)
    marks = [(cid, mk) for cid, mk, _ in raw_marks]
    assert ("c1", "possible_duplicate") in marks
    assert ("c2", "possible_duplicate") in marks
    assert ("c3", "possible_duplicate") in marks
    c1_msgs = [msg for cid, mk, msg in raw_marks if cid == "c1" and mk == "possible_duplicate"]
    assert any("POU5F1" in msg and "ENSG00000204531" in msg for msg in c1_msgs)

    # Cross-paper isolation holds even under job="within_entry", and mouse Oct4 respects taxon
    ev_diff_paper = explain_claim_equivalence(
        {"subject": oct4_id, "predicate": "positively_associated_with", "object": tsc1, "direction": "increase", "comparison": cont},
        {"subject": oct4_lbl, "predicate": "positively_associated_with", "object": tsc1, "direction": "increase", "comparison": cont},
        job="within_entry",
        reg=reg,
        repo_root=REPO_ROOT,
        context_a=_ctx("ctx1", taxon=HUMAN),
        context_b=_ctx("ctx1", taxon=HUMAN),
        paper_id_a="PMC1",
        paper_id_b="PMC2",
    )
    assert ev_diff_paper["equivalent"] is False
    assert ev_diff_paper["possible_duplicate"] is False

    ev_mouse = explain_claim_equivalence(
        {"subject": oct4_id, "predicate": "positively_associated_with", "object": tsc1, "direction": "increase", "comparison": cont},
        {"subject": {"kind": "gene", "label": "Oct4"}, "predicate": "positively_associated_with", "object": tsc1, "direction": "increase", "comparison": cont},
        job="within_entry",
        reg=reg,
        repo_root=REPO_ROOT,
        context_a=_ctx("ctx1", taxon=HUMAN),
        context_b=_ctx("ctx1", taxon=MOUSE),
        paper_id_a="PMC1",
        paper_id_b="PMC1",
    )
    assert ev_mouse["equivalent"] is False


def test_f3_short_label_only_terms_scoped_to_paper(tmp_path: Path, reg: Registry) -> None:
    out = {"kind": "measured_outcome", "label": "cell size"}
    short_proc = {"kind": "pathway_or_process", "label": "TSC"}
    ctx = [_ctx("ctx1")]
    row_a, row_b, cm = _compile_pair(
        tmp_path / "short_proc",
        reg,
        paper_a={
            "paper_id": "PMC9980021",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE82001")],
            "claims": [_claim("c1", short_proc, "positively_associated_with", out, "increase", comparison={"type": "continuous"})],
        },
        paper_b={
            "paper_id": "PMC9980022",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE82002")],
            "claims": [_claim("c1", short_proc, "positively_associated_with", out, "increase", comparison={"type": "continuous"})],
        },
    )
    ev = explain_claim_equivalence(row_a, row_b, reg=reg, repo_root=REPO_ROOT)
    assert ev["equivalent"] is False
    assert ev["would_form_edge"] is False
    assert ev["blocked_by_per_paper_isolation"] is True
    assert len(cm["links"]) == 2
    assert all(lk["status"] == "claim" for lk in cm["links"])


def test_blind_pass_uses_canonical_helper_and_job_mode(reg: Registry) -> None:
    c_primary = {
        "claim_id": "c1",
        "subject": {"action": "treatment", "entity": {"kind": "chemical", "label": "Rapamycin", "id": "CHEBI:9168"}},
        "predicate": "decreases",
        "object": {"kind": "protein", "label": "Phospho-S6", "id": "PR:000001"},
        "direction": "decrease",
    }
    c_blind = {
        "claim_id": "b1",
        "subject": {"action": "treatment", "entity": {"kind": "chemical", "label": "sirolimus", "id": "chebi:9168"}},
        "predicate": "decreases",
        "object": {"kind": "protein", "label": "p-S6 ribosomal protein", "id": "pr:000001"},
        "direction": "decrease",
    }
    ev = explain_claim_equivalence(c_primary, c_blind, job="blind_pass", repo_root=REPO_ROOT)
    assert ev["job"] == "blind_pass"
    assert ev["equivalent"] is True
    assert ev["link_key_a"] == blind_pass_finding_key(c_primary, repo_root=REPO_ROOT)
    assert ev["link_key_b"] == blind_pass_finding_key(c_blind, repo_root=REPO_ROOT)

    res = compare_claim_sets(
        {"schema_version": "0.3", "paper_id": "PMC1", "claims": [c_primary]},
        {"schema_version": "0.3", "paper_id": "PMC1", "claims": [c_blind]},
    )
    assert res["summary"]["matched"] == 1
    assert res["summary"]["blind_only"] == 0


def test_kill_remaining_mutants_r1_r6_e11_e13_and_f8_caching(
    tmp_path: Path,
    reg: Registry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # e11: aliases must NOT override per_paper-isolated unresolved entities
    c_dis_a = {
        "subject": {"kind": "disease", "label": "tumour"},
        "predicate": "associated_with",
        "object": {"kind": "measured_outcome", "label": "overall survival"},
        "direction": "not_stated",
        "context_id": "ctx1",
    }
    c_dis_b = {**c_dis_a, "subject": {"kind": "disease", "label": "tumor"}}
    assert claims_equivalent(
        c_dis_a,
        c_dis_b,
        job="exploration",
        reg=reg,
        repo_root=REPO_ROOT,
        use_aliases=True,
        aliases={("disease", "tumour"): "tumor"},
        paper_id_a="PMC1",
        paper_id_b="PMC1",
    ) is False

    # e13: defined_as stays in key so same-label different-definition outcomes stay distinct
    c_def_a = {
        "subject": {"kind": "measured_outcome", "label": "clinical responder", "defined_as": "decrease >= 50%"},
        "predicate": "positively_associated_with",
        "object": {"kind": "gene", "id": TSC2_HS, "label": "TSC2"},
        "direction": "increase",
        "comparison": {"type": "continuous"},
        "context_id": "ctx1",
    }
    c_def_b = {**c_def_a, "subject": {"kind": "measured_outcome", "label": "clinical responder", "defined_as": "decrease >= 25%"}}
    ev_def = explain_claim_equivalence(c_def_a, c_def_b, reg=reg, repo_root=REPO_ROOT, paper_id_a="PMC1", paper_id_b="PMC2")
    assert ev_def["equivalent"] is False
    assert ev_def["subject_node_a"] != ev_def["subject_node_b"]

    # r1: identical endpoints/context/comparison/conditions with different predicate families stay distinct
    c_binds = {
        "subject": {"kind": "protein", "id": TSC2_HS, "label": "TSC2"},
        "predicate": "binds",
        "object": {"kind": "protein", "id": TSC1_HS, "label": "TSC1"},
        "direction": "present",
        "context_id": "ctx1",
    }
    c_marker = {**c_binds, "predicate": "marker_of"}
    ev_r1 = explain_claim_equivalence(c_binds, c_marker, reg=reg, repo_root=REPO_ROOT, paper_id_a="PMC1", paper_id_b="PMC2")
    assert ev_r1["predicate_family_match"] is False
    assert ev_r1["equivalent"] is False

    # r6: two_group differs_between stays directed (swapped subject/object are NOT equivalent)
    comp_2g = {"type": "two_group", "comparator": {"label": "healthy"}}
    ctx = [_ctx("ctx1")]
    gene_x = {"kind": "gene", "id": TSC2_HS, "label": "TSC2"}
    gene_y = {"kind": "gene", "id": TSC1_HS, "label": "TSC1"}
    r_2g_a, r_2g_b, cm_2g = _compile_pair(
        tmp_path / "r6_two_group",
        reg,
        paper_a={
            "paper_id": "PMC9980031",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE83001")],
            "claims": [_claim("c1", gene_x, "differs_between", gene_y, "increase", comparison=comp_2g)],
        },
        paper_b={
            "paper_id": "PMC9980032",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE83002")],
            "claims": [_claim("c1", gene_y, "differs_between", gene_x, "increase", comparison=comp_2g)],
        },
    )
    ev_r6 = explain_claim_equivalence(r_2g_a, r_2g_b, reg=reg, repo_root=REPO_ROOT)
    assert ev_r6["family_a"] == "differs_between"
    assert ev_r6["directed"] is True
    assert ev_r6["equivalent"] is False
    assert ev_r6["orientation"] == "swapped_directed_mismatch"
    assert len(cm_2g["links"]) == 2

    # F8: alias loaders cache YAML & ID alias lookups across calls
    a1 = load_map_aliases(REPO_ROOT)
    a2 = load_map_aliases(REPO_ROOT)
    assert a1 == a2
    id1 = build_id_aliases(reg, {"HGNC:12363"})
    monkeypatch.setattr(reg, "get", lambda _tid: (_ for _ in ()).throw(AssertionError("cache miss")))
    id2 = build_id_aliases(reg, {"HGNC:12363"})
    assert id1 == id2 == {"HGNC:12363": TSC2_HS}


def test_n3_blind_pass_ignores_comparison_and_free_text_keeps_form_and_modality(reg: Registry) -> None:
    tsc2_gene = {"kind": "gene", "id": TSC2_HS, "label": "TSC2"}
    cell_growth = {"kind": "measured_outcome", "label": "cell growth", "unit": "OD600"}

    # 1. Perturbation detail/dose/time variations and description/unit differences still match in blind_pass
    c_detail_upper = {
        "claim_id": "p1",
        "subject": {"action": "mutation", "entity": tsc2_gene, "detail": "R611Q", "dose": {"value": 10, "unit": "nM"}},
        "predicate": "decreases",
        "object": cell_growth,
        "direction": "decrease",
    }
    c_detail_lower = {
        "claim_id": "b1",
        "subject": {"action": "mutation", "entity": tsc2_gene, "detail": "r611q", "time": {"value": 24, "unit": "h"}},
        "predicate": "decreases",
        "object": {"kind": "measured_outcome", "label": "cell growth"},
        "direction": "decrease",
    }
    c_detail_omitted = {
        "claim_id": "b2",
        "subject": {"action": "mutation", "entity": tsc2_gene},
        "predicate": "decreases",
        "object": {"kind": "measured_outcome", "label": "cell growth"},
        "direction": "decrease",
    }
    k_upper = blind_pass_finding_key(c_detail_upper, repo_root=REPO_ROOT)
    assert k_upper == blind_pass_finding_key(c_detail_lower, repo_root=REPO_ROOT)
    assert k_upper == blind_pass_finding_key(c_detail_omitted, repo_root=REPO_ROOT)
    ev_detail = explain_claim_equivalence(c_detail_upper, c_detail_omitted, job="blind_pass", repo_root=REPO_ROOT)
    assert ev_detail["equivalent"] is True
    assert ev_detail["link_key_a"] == ev_detail["link_key_b"] == k_upper

    # 2. comparison (two_group vs omitted) is ignored when computing the blind_pass predicate family
    c_assoc_two_group = {
        "claim_id": "p2",
        "subject": {"kind": "gene", "id": TSC1_HS, "label": "TSC1"},
        "predicate": "positively_associated_with",
        "object": {"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic disease"},
        "direction": "increase",
        "comparison": {"type": "two_group", "comparator": {"label": "controls"}},
    }
    c_assoc_plain = {
        "claim_id": "b3",
        "subject": {"kind": "gene", "id": TSC1_HS, "label": "TSC1"},
        "predicate": "positively_associated_with",
        "object": {"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic disease"},
        "direction": "increase",
    }
    c_differs = {
        "claim_id": "b4",
        "subject": {"kind": "gene", "id": TSC1_HS, "label": "TSC1"},
        "predicate": "differs_between",
        "object": {"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic disease"},
        "direction": "increase",
    }
    assert blind_pass_finding_key(c_assoc_two_group, repo_root=REPO_ROOT) == blind_pass_finding_key(c_assoc_plain, repo_root=REPO_ROOT)
    assert blind_pass_finding_key(c_assoc_two_group, repo_root=REPO_ROOT) == blind_pass_finding_key(c_differs, repo_root=REPO_ROOT)
    ev_comp = explain_claim_equivalence(c_assoc_two_group, c_assoc_plain, job="blind_pass", repo_root=REPO_ROOT)
    assert ev_comp["equivalent"] is True
    assert ev_comp["link_key_a"] == ev_comp["link_key_b"]

    res = compare_claim_sets(
        {"schema_version": "0.4", "paper_id": "PMC1", "claims": [c_detail_upper, c_assoc_two_group]},
        {"schema_version": "0.4", "paper_id": "PMC1", "claims": [c_detail_lower, c_assoc_plain]},
    )
    assert res["summary"]["matched"] == 2
    assert res["summary"]["blind_only"] == 0

    # 3. Structured form (phospho vs total) and modality (rna vs protein) stay separate in blind_pass
    c_total_prot = {
        "claim_id": "p3",
        "subject": {"action": "treatment", "entity": {"kind": "chemical", "id": "CHEBI:9168", "label": "rapamycin"}},
        "predicate": "decreases",
        "object": {"kind": "protein", "id": TSC2_HS, "label": "TSC2"},
        "direction": "decrease",
    }
    c_phospho_form = {
        **c_total_prot,
        "claim_id": "b5",
        "object": {
            "kind": "protein",
            "id": TSC2_HS,
            "label": "TSC2",
            "form": {"modifications": [{"type": "phosphorylation", "residue": "S", "position": 939}]},
        },
    }
    c_total_rna = {
        **c_total_prot,
        "claim_id": "b6",
        "object": {"kind": "rna", "id": TSC2_HS, "label": "TSC2"},
    }
    assert blind_pass_finding_key(c_total_prot, repo_root=REPO_ROOT) != blind_pass_finding_key(c_phospho_form, repo_root=REPO_ROOT)
    assert blind_pass_finding_key(c_total_prot, repo_root=REPO_ROOT) != blind_pass_finding_key(c_total_rna, repo_root=REPO_ROOT)


def test_within_entry_guards_rank_conflicts_direction_and_n6_message(
    reg: Registry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from a4b.claim_identity import _GENE_LABEL_CACHE

    cont = {"type": "continuous"}
    tsc1 = {"kind": "gene", "id": TSC1_HS, "label": "TSC1"}
    oct4_id = {"kind": "gene", "id": "ENSG00000204531", "label": "OCT4"}
    oct4_lbl = {"kind": "gene", "label": "OCT4"}

    def _entry_for(claims: list[dict[str, Any]], taxon: str = HUMAN) -> dict[str, Any]:
        return {
            "paper": {"paper_id": "PMC9981001"},
            "experiments": {"contexts": [_ctx("ctx1", taxon=taxon)], "experiments": [_exp("e1")]},
            "claims": {"claims": claims},
        }

    # w6 & N4: opposite directions are NOT grouped as possible_duplicate in either entry_marks or explain_claim_equivalence
    c_inc = _claim("c1", oct4_id, "positively_associated_with", tsc1, "increase", comparison=cont)
    c_dec = _claim("c2", oct4_lbl, "negatively_associated_with", tsc1, "decrease", comparison=cont)
    assert within_entry_possible_duplicates(_entry_for([c_inc, c_dec]), reg, repo_root=REPO_ROOT) == {}
    ev_opp = explain_claim_equivalence(
        c_inc, c_dec, job="within_entry", reg=reg, repo_root=REPO_ROOT, context_a=_ctx("ctx1"), context_b=_ctx("ctx1"),
        paper_id_a="PMC9981001", paper_id_b="PMC9981001",
    )
    assert ev_opp["possible_duplicate"] is False

    # N4: explain_claim_equivalence(job="within_entry") applies map aliases just like within_entry_possible_duplicates
    c_os_1 = _claim("c1", {"kind": "gene", "id": FBXL8_HS, "label": "FBXL8"}, "negatively_associated_with",
                    {"kind": "measured_outcome", "label": "overall survival"}, "decrease", comparison={"type": "survival"})
    c_os_2 = _claim("c2", {"kind": "gene", "id": FBXL8_HS, "label": "FBXL8"}, "negatively_associated_with",
                    {"kind": "measured_outcome", "label": "overall survival (OS)"}, "decrease", comparison={"type": "survival"})
    ev_we_alias = explain_claim_equivalence(
        c_os_1, c_os_2, job="within_entry", reg=reg, repo_root=REPO_ROOT, context_a=_ctx("ctx1"), context_b=_ctx("ctx1"),
        paper_id_a="PMC9981001", paper_id_b="PMC9981001",
    )
    assert ev_we_alias["equivalent"] is True
    assert ev_we_alias["possible_duplicate"] is True
    assert ev_we_alias["matched_via_alias"] is True

    # N6: family/synonym label resolution names the canonical gene symbol + ID in the mark message
    hsp90_id = _resolve_gene_label_ids(reg, "Hsp90", HUMAN)
    assert hsp90_id == ("ENSG00000080824",)
    c_hsp_id = _claim("c1", {"kind": "protein", "id": TSC1_HS, "label": "TSC1"}, "binds",
                      {"kind": "protein", "id": "ENSG00000080824", "label": "HSP90AA1"}, "present")
    c_hsp_lbl = _claim("c2", {"kind": "protein", "id": TSC1_HS, "label": "TSC1"}, "binds",
                       {"kind": "protein", "label": "Hsp90"}, "present")
    n6_marks = entry_marks(_entry_for([c_hsp_id, c_hsp_lbl]), REPO_ROOT, reg=reg)
    c1_n6 = [msg for cid, mk, msg in n6_marks if cid == "c1" and mk == "possible_duplicate"]
    assert len(c1_n6) == 1
    assert "Hsp90" in c1_n6[0] and "HSP90AA1" in c1_n6[0] and "ENSG00000080824" in c1_n6[0]

    # w1: ambiguous gene synonym held by >=2 genes (no rank 0/1 override) must NOT resolve or be marked
    amb_row = reg._db.execute(
        "SELECT k.key, GROUP_CONCAT(t.id) FROM keys k JOIN terms t ON t.seq=k.seq "
        "WHERE k.rank=2 AND t.type='gene' AND t.taxon=? AND length(k.key) BETWEEN 3 AND 6 "
        "GROUP BY k.key HAVING COUNT(DISTINCT t.id) >= 2 "
        "AND k.key NOT IN (SELECT key FROM keys k2 JOIN terms t2 ON t2.seq=k2.seq "
        "WHERE k2.rank IN (0,1) AND t2.type='gene' AND t2.taxon=?) LIMIT 1",
        (HUMAN, HUMAN),
    ).fetchone()
    assert amb_row is not None
    amb_key, amb_ids = amb_row[0], amb_row[1].split(",")
    assert len(_resolve_gene_label_ids(reg, amb_key, HUMAN)) >= 2
    c_amb_id = _claim("c1", {"kind": "gene", "id": amb_ids[0], "label": amb_key.upper()}, "positively_associated_with", tsc1, "increase", comparison=cont)
    c_amb_lbl = _claim("c2", {"kind": "gene", "label": amb_key.upper()}, "positively_associated_with", tsc1, "increase", comparison=cont)
    assert within_entry_possible_duplicates(_entry_for([c_amb_id, c_amb_lbl]), reg, repo_root=REPO_ROOT) == {}

    # w3: rank-0 canonical gene name of B wins over a rank-2 synonym collision on A
    coll_row = reg._db.execute(
        "SELECT k.key, t.id, "
        "(SELECT t0.id FROM keys k0 JOIN terms t0 ON t0.seq=k0.seq "
        " WHERE k0.key=k.key AND k0.rank=0 AND t0.type='gene' AND t0.taxon=? LIMIT 1) "
        "FROM keys k JOIN terms t ON t.seq=k.seq "
        "WHERE k.rank=2 AND t.type='gene' AND t.taxon=? AND length(k.key) BETWEEN 3 AND 6 "
        "AND EXISTS (SELECT 1 FROM keys k0 JOIN terms t0 ON t0.seq=k0.seq "
        " WHERE k0.key=k.key AND k0.rank=0 AND t0.type='gene' AND t0.taxon=? AND t0.id<>t.id) LIMIT 1",
        (HUMAN, HUMAN, HUMAN),
    ).fetchone()
    assert coll_row is not None
    coll_key, gene_a, gene_b = coll_row
    assert _resolve_gene_label_ids(reg, coll_key.upper(), HUMAN) == (gene_b,)
    c_coll_a = _claim("c1", {"kind": "gene", "id": gene_a, "label": coll_key.upper()}, "positively_associated_with", tsc1, "increase", comparison=cont)
    c_coll_b = _claim("c2", {"kind": "gene", "id": gene_b, "label": coll_key.upper()}, "positively_associated_with", tsc1, "increase", comparison=cont)
    c_coll_lbl = _claim("c3", {"kind": "gene", "label": coll_key.upper()}, "positively_associated_with", tsc1, "increase", comparison=cont)
    dups_coll = within_entry_possible_duplicates(_entry_for([c_coll_a, c_coll_b, c_coll_lbl]), reg, repo_root=REPO_ROOT)
    assert "c1" not in dups_coll
    assert {cid for cid, _ in dups_coll["c2"]} == {"c3"}
    assert {cid for cid, _ in dups_coll["c3"]} == {"c2"}

    # w4: _label_conflicts entries in SQLite must be skipped during label lookup
    conf_id = "ENSG00000141510"
    conf_term = reg.get(conf_id)
    assert conf_term is not None and conf_id not in getattr(reg, "_seed", {})
    monkeypatch.setattr(reg, "_label_conflicts", set(reg._label_conflicts) | {conf_id})
    _GENE_LABEL_CACHE.pop(reg, None)
    try:
        assert conf_id not in _resolve_gene_label_ids(reg, conf_term["name"], HUMAN)
    finally:
        _GENE_LABEL_CACHE.pop(reg, None)


def test_n1_light_install_imports_without_dataset_deps() -> None:
    blocked = sorted(DATASETS_PACKAGES)
    code = (
        "import importlib.abc, sys\n"
        f"_BLOCKED = set({blocked!r})\n"
        "class _Block(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname.split('.')[0] in _BLOCKED:\n"
        "            raise ModuleNotFoundError(f'blocked: {fullname}', name=fullname)\n"
        "        return None\n"
        "sys.meta_path.insert(0, _Block())\n"
        "from a4b.blind_pass import compare_claim_sets\n"
        "from a4b.claim_identity import blind_pass_finding_key, within_entry_possible_duplicates\n"
        "from a4b.schema_v02 import entry_marks\n"
        "c1 = {'claim_id': 'c1', 'subject': {'kind': 'gene', 'id': 'ENSG00000103197', 'label': 'TSC2'}, "
        "'predicate': 'positively_associated_with', 'object': {'kind': 'gene', 'id': 'ENSG00000165699', 'label': 'TSC1'}, "
        "'direction': 'increase', 'context_id': 'ctx1', 'asserted_strength': 'associational', 'backed_by': ['e1']}\n"
        "c2 = dict(c1, claim_id='c2', subject={'kind': 'protein', 'id': 'ENSG00000103197', 'label': 'TSC2'})\n"
        "assert blind_pass_finding_key(c1)\n"
        "assert compare_claim_sets({'claims': [c1]}, {'claims': [c1]})['summary']['matched'] == 1\n"
        "entry = {'paper': {'paper_id': 'PMC1'}, 'experiments': {'contexts': [{'context_id': 'ctx1', 'taxon': 'NCBITaxon:9606'}], "
        "'experiments': [{'experiment_id': 'e1', 'design': 'cross_sectional'}]}, 'claims': {'claims': [c1, c2]}}\n"
        "assert isinstance(within_entry_possible_duplicates(entry, None), dict)\n"
        "assert isinstance(entry_marks(entry), list)\n"
        "leaked = sorted(set(sys.modules) & _BLOCKED)\n"
        "assert not leaked, f'heavy deps imported: {leaked}'\n"
        "print('LIGHT_OK')\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    res = subprocess.run([sys.executable, "-c", code], cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr + res.stdout
    assert res.stdout.strip() == "LIGHT_OK"


def test_r3_registry_own_names_vs_common_phospho_notations(tmp_path: Path, reg: Registry) -> None:
    siro = {"action": "treatment", "entity": {"kind": "chemical", "id": "CHEBI:9168", "label": "sirolimus"}}
    comp = {"type": "two_group", "comparator": {"label": "control"}}
    ctx = [_ctx("ctx1")]
    var_siro = {**siro, "delivery": {"mode": "in_culture"}}

    # Probe 03: official names/synonyms of a gene's own resolved registry term must merge into 1 edge and carry no cue mark
    probe03_pairs = [
        ("AGER", "advanced glycosylation end-product specific receptor"),
        ("TFF1", "protein pS2"),
        ("SMURF2", "SMAD ubiquitination regulatory factor 2"),
        ("DYRK1A", "dual specificity tyrosine phosphorylation regulated kinase 1A"),
        ("EIF4EBP1", "phosphorylated heat- and acid-stable protein regulated by insulin 1"),
        ("MGMT", "methylated-DNA--protein-cysteine methyltransferase"),
        ("PHAX", "phosphorylated adaptor for RNA export"),
        ("LAT", "36 kDa phospho-tyrosine adapter protein"),
        ("FOLH1", "N-acetylated alpha-linked acidic dipeptidase 1"),
        ("ZNF101", "zinc finger protein 101 (Y2)"),
    ]
    for idx, (sym, alias) in enumerate(probe03_pairs):
        ids = _resolve_gene_label_ids(reg, sym, HUMAN)
        assert len(ids) == 1, sym
        _, _, cm = _compile_pair(
            tmp_path / f"p03_{idx}",
            reg,
            paper_a={
                "paper_id": f"PMC9971{idx:03d}",
                "contexts": ctx,
                "experiments": [_exp("e1", dataset_id=f"GSE92{idx:03d}1", variable=var_siro)],
                "claims": [_claim("c1", siro, "decreases", {"kind": "protein", "id": ids[0], "label": sym}, "decrease", comparison=comp)],
            },
            paper_b={
                "paper_id": f"PMC9972{idx:03d}",
                "contexts": ctx,
                "experiments": [_exp("e1", dataset_id=f"GSE92{idx:03d}2", variable=var_siro)],
                "claims": [_claim("c1", siro, "decreases", {"kind": "protein", "id": ids[0], "label": alias}, "decrease", comparison=comp)],
            },
        )
        assert len(cm["links"]) == 1, f"{sym} vs {alias} split"
        assert cm["links"][0]["status"] == "edge"
        ent_b = read_entry(tmp_path / f"p03_{idx}" / "papers" / f"PMC9972{idx:03d}"[:7] / f"PMC9972{idx:03d}", reg, REPO_ROOT)
        entry_docs = {
            "paper": ent_b["paper"],
            "experiments": {"contexts": list(ent_b["contexts"].values()), "experiments": ent_b["experiments"]},
            "claims": {"claims": [c["stored"] for c in ent_b["claims"]]},
        }
        assert entry_marks(entry_docs, REPO_ROOT, reg=reg) == []
        assert entry_marks(entry_docs, REPO_ROOT) == []

    # Probe 04: common phospho notations stay apart from total protein and trigger label_modification_without_form
    probe04_cases = [
        ("AKT1", "p-AKT"),
        ("AKT1", "pAKT"),
        ("STAT3", "p-STAT3"),
        ("STAT3", "pSTAT3"),
        ("MAPK1", "p-ERK1/2"),
        ("MAPK14", "p-p38"),
        ("AKT1", "AKT S473"),
        ("MTOR", "mTOR S2448"),
        ("MAPK1", "pERK"),
        ("MAPK1", "Phospho-ERK"),
    ]
    for idx, (sym, lbl) in enumerate(probe04_cases):
        ids = _resolve_gene_label_ids(reg, sym, HUMAN)
        assert len(ids) == 1, sym
        _, _, cm = _compile_pair(
            tmp_path / f"p04_{idx}",
            reg,
            paper_a={
                "paper_id": f"PMC9973{idx:03d}",
                "contexts": ctx,
                "experiments": [_exp("e1", dataset_id=f"GSE93{idx:03d}1", variable=var_siro)],
                "claims": [_claim("c1", siro, "decreases", {"kind": "protein", "id": ids[0], "label": sym}, "decrease", comparison=comp)],
            },
            paper_b={
                "paper_id": f"PMC9974{idx:03d}",
                "contexts": ctx,
                "experiments": [_exp("e1", dataset_id=f"GSE93{idx:03d}2", variable=var_siro)],
                "claims": [_claim("c1", siro, "decreases", {"kind": "protein", "id": ids[0], "label": lbl}, "decrease", comparison=comp)],
            },
        )
        assert len(cm["links"]) == 2, f"{sym} vs {lbl} merged"
        assert all(lk["status"] == "claim" for lk in cm["links"])
        ent_b = read_entry(tmp_path / f"p04_{idx}" / "papers" / f"PMC9974{idx:03d}"[:7] / f"PMC9974{idx:03d}", reg, REPO_ROOT)
        entry_docs = {
            "paper": ent_b["paper"],
            "experiments": {"contexts": list(ent_b["contexts"].values()), "experiments": ent_b["experiments"]},
            "claims": {"claims": [c["stored"] for c in ent_b["claims"]]},
        }
        marks = [(cid, mk) for cid, mk, _ in entry_marks(entry_docs, REPO_ROOT, reg=reg)]
        assert ("c1", "label_modification_without_form") in marks, lbl


def test_r3_form_canonicalization_and_blind_reg_casefold(tmp_path: Path, reg: Registry) -> None:
    akt = "ENSG00000142208"
    s473 = {"type": "phosphorylation", "residue": "S", "position": 473}
    t308 = {"type": "phosphorylation", "residue": "T", "position": 308}
    siro = {"action": "treatment", "entity": {"kind": "chemical", "id": "CHEBI:9168", "label": "sirolimus"}}
    comp = {"type": "two_group", "comparator": {"label": "control"}}
    ctx = [_ctx("ctx1")]
    var_siro = {**siro, "delivery": {"mode": "in_culture"}}

    # R3-F1: reordered form.modifications and case-variant form.isoform match in blind_pass and claims_map
    c_a = {
        "claim_id": "c1",
        "predicate": "decreases",
        "direction": "decrease",
        "context_id": "ctx1",
        "subject": {**siro, "detail": "10 nM", "dose": {"value": 10, "unit": "nM"}},
        "object": {"kind": "protein", "id": akt, "label": "AKT1", "form": {"modifications": [s473, t308], "isoform": "Isoform 2"}},
        "comparison": comp,
    }
    c_b = {
        **copy.deepcopy(c_a),
        "subject": {"action": "treatment", "entity": {"kind": "chemical", "id": "chebi:9168", "label": "rapamycin"}},
        "object": {"kind": "protein", "id": akt.lower(), "label": "AKT1", "form": {"modifications": [t308, s473], "isoform": "isoform 2"}},
    }
    assert blind_pass_finding_key(c_a, repo_root=REPO_ROOT, reg=reg) == blind_pass_finding_key(c_b, repo_root=REPO_ROOT, reg=reg)
    ev_bp = explain_claim_equivalence(c_a, c_b, job="blind_pass", reg=reg, repo_root=REPO_ROOT)
    assert ev_bp["equivalent"] is True
    assert ev_bp["link_key_a"] == ev_bp["link_key_b"] == blind_pass_finding_key(c_a, repo_root=REPO_ROOT, reg=reg)

    # x15: lowercase CURIE compared against canonical registry hit with reg passed
    c_upper_id = {
        "claim_id": "c1",
        "subject": {"action": "treatment", "entity": {"kind": "chemical", "id": "CHEBI:9168", "label": "sirolimus"}},
        "predicate": "decreases",
        "object": {"kind": "protein", "id": TSC2_HS, "label": "TSC2"},
        "direction": "decrease",
    }
    c_lower_id = {
        "claim_id": "b1",
        "subject": {"action": "treatment", "entity": {"kind": "chemical", "id": "chebi:9168", "label": "rapamycin"}},
        "predicate": "decreases",
        "object": {"kind": "protein", "id": TSC2_HS.lower(), "label": "TSC2"},
        "direction": "decrease",
    }
    assert blind_pass_finding_key(c_upper_id, repo_root=REPO_ROOT, reg=reg) == blind_pass_finding_key(c_lower_id, repo_root=REPO_ROOT, reg=reg)
    assert explain_claim_equivalence(c_upper_id, c_lower_id, job="blind_pass", reg=reg, repo_root=REPO_ROOT)["equivalent"] is True

    _, _, cm_form = _compile_pair(
        tmp_path / "form_canon",
        reg,
        paper_a={
            "paper_id": "PMC9975001",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE94001", variable=var_siro)],
            "claims": [_claim("c1", siro, "decreases", {"kind": "protein", "id": akt, "label": "AKT1", "form": {"modifications": [s473, t308], "isoform": "Isoform 2"}}, "decrease", comparison=comp)],
        },
        paper_b={
            "paper_id": "PMC9975002",
            "contexts": ctx,
            "experiments": [_exp("e1", dataset_id="GSE94002", variable=var_siro)],
            "claims": [_claim("c1", siro, "decreases", {"kind": "protein", "id": akt, "label": "AKT1", "form": {"modifications": [t308, s473], "isoform": "isoform 2"}}, "decrease", comparison=comp)],
        },
    )
    assert len(cm_form["links"]) == 1
    assert cm_form["links"][0]["status"] == "edge"


def test_r3_within_entry_parity_and_missing_scalars(reg: Registry) -> None:
    cont = {"type": "continuous"}
    tsc1 = {"kind": "gene", "id": TSC1_HS, "label": "TSC1"}
    oct4_id = {"kind": "gene", "id": "ENSG00000204531", "label": "OCT4"}
    pou_id = {"kind": "gene", "id": "ENSG00000204531", "label": "POU5F1"}
    oct4_lbl = {"kind": "gene", "label": "OCT4"}
    ctx1 = _ctx("ctx1", taxon=HUMAN)
    ctx2 = _ctx("ctx2", taxon=HUMAN)

    def _entry_for(claims: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "paper": {"paper_id": "PMC9976001"},
            "experiments": {"contexts": [ctx1, ctx2], "experiments": [_exp("e1")]},
            "claims": {"claims": claims},
        }

    # R3-F2 & R3-F3 (x23): parity between within_entry_possible_duplicates and explain_claim_equivalence
    c_id = _claim("c1", oct4_id, "positively_associated_with", tsc1, "increase", comparison=cont)
    c_id_rep = _claim("c2", oct4_id, "positively_associated_with", tsc1, "increase", comparison=cont)
    c_id_diff_lbl = _claim("c2", pou_id, "positively_associated_with", tsc1, "increase", comparison=cont)
    c_lbl_ctx2 = _claim("c2", oct4_lbl, "positively_associated_with", tsc1, "increase", comparison=cont, context_id="ctx2")

    assert within_entry_possible_duplicates(_entry_for([c_id, c_id_rep]), reg, repo_root=REPO_ROOT) == {}
    assert entry_marks(_entry_for([c_id, c_id_rep]), REPO_ROOT, reg=reg) == []
    assert explain_claim_equivalence(
        c_id, c_id_rep, job="within_entry", reg=reg, repo_root=REPO_ROOT,
        context_a=ctx1, context_b=ctx1, paper_id_a="PMC9976001", paper_id_b="PMC9976001",
    )["possible_duplicate"] is False

    assert within_entry_possible_duplicates(_entry_for([c_id, c_id_diff_lbl]), reg, repo_root=REPO_ROOT) == {}
    assert explain_claim_equivalence(
        c_id, c_id_diff_lbl, job="within_entry", reg=reg, repo_root=REPO_ROOT,
        context_a=ctx1, context_b=ctx1, paper_id_a="PMC9976001", paper_id_b="PMC9976001",
    )["possible_duplicate"] is False

    assert within_entry_possible_duplicates(_entry_for([c_id, c_lbl_ctx2]), reg, repo_root=REPO_ROOT) == {}
    assert explain_claim_equivalence(
        c_id, c_lbl_ctx2, job="within_entry", reg=reg, repo_root=REPO_ROOT,
        context_a=ctx1, context_b=ctx2, paper_id_a="PMC9976001", paper_id_b="PMC9976001",
    )["possible_duplicate"] is False

    # x13: within_entry with missing paper_id must NOT treat claims as same paper
    ev_missing_pid = explain_claim_equivalence(
        c_id, c_id_rep, job="within_entry", reg=reg, repo_root=REPO_ROOT,
        context_a=ctx1, context_b=ctx1, paper_id_a=None, paper_id_b=None,
    )
    assert ev_missing_pid["equivalent"] is False
    assert ev_missing_pid["possible_duplicate"] is False

    # x16: job='replication' on same-paper alias pair keeps equivalent=False while possible_duplicate=True
    c_os_1 = _claim("c1", {"kind": "gene", "id": FBXL8_HS, "label": "FBXL8"}, "negatively_associated_with",
                    {"kind": "measured_outcome", "label": "overall survival"}, "decrease", comparison={"type": "survival"})
    c_os_2 = _claim("c2", {"kind": "gene", "id": FBXL8_HS, "label": "FBXL8"}, "negatively_associated_with",
                    {"kind": "measured_outcome", "label": "overall survival (OS)"}, "decrease", comparison={"type": "survival"})
    ev_rep_alias = explain_claim_equivalence(
        c_os_1, c_os_2, job="replication", reg=reg, repo_root=REPO_ROOT,
        context_a=ctx1, context_b=ctx1, paper_id_a="PMC9976001", paper_id_b="PMC9976001",
    )
    assert ev_rep_alias["equivalent"] is False
    assert ev_rep_alias["possible_duplicate"] is True

    # R3-F4 (x17, x18): exotic missing scalars handled cleanly without pandas
    for missing in (
        None, float("nan"), np.nan, np.float32("nan"), pd.NA, pd.NaT,
        np.datetime64("NaT"), np.timedelta64("NaT"), decimal.Decimal("NaN"), decimal.Decimal("sNaN"), complex("nan"),
    ):
        assert _is_missing_scalar(missing) is True, repr(missing)
    for present in (
        0, 1.5, np.float64(1.0), np.int64(3), True, np.bool_(False), "", "nan",
        np.datetime64("2020-01-01"), np.timedelta64(1, "D"), decimal.Decimal("1"), complex(1, 2), [], {}, (),
    ):
        assert _is_missing_scalar(present) is False, repr(present)

