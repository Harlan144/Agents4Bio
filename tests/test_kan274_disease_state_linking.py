"""KAN-274: disease_state MONDO resolution, non-blocking checker mark, and graded context.disease_state linking."""

from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path
import re
import shutil
import socket
import sys
from typing import Any

import jsonschema
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.compiler import compile_edge_views
from a4b.disease_view import (
    DISEASE_CONTEXT_GRADE,
    DISEASE_CONTEXT_LINK_TYPE,
    DISEASE_MATCH,
    DISEASE_MATCH_ALIAS,
    _resolve_context_disease_state,
    disease_view,
    render_disease_view,
)
from a4b.imports import build_open_targets_tables
from a4b.paper_check_v02 import check_entry
from a4b.registry import (
    MONDO_EXACT_SYNONYMS,
    MONDO_EXACT_SYNONYMS_SHA256,
    Registry,
    is_non_disease_state_label,
    is_short_disease_abbreviation,
)
from a4b.site import SCHEMA_FILE, export_site_data, render_disease_page
import web.build as web_build
from ot_synth_fixture import (
    SYNTH_DISEASE,
    SYNTH_DISEASE_ALT,
    SYNTH_DISEASE_NAME,
    SYNTH_DISEASE_RAW,
    SYNTH_GENE_B,
    SYNTH_MOUSE_B,
    patch_registry_load,
    with_synth_ot_registry,
)

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
HUMAN = "NCBITaxon:9606"
MOUSE = "NCBITaxon:10090"
KIDNEY = "UBERON:0002113"
RNA_SEQ = "OBI:0001271"
SYNTH_ALIAS = "SYNTH_COND_A"
SYNTH_AMBIG_ALIAS = "SYNTH_SHARED_ALIAS"
SUBTYPE_DISEASE = "MONDO:0008612"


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
        "synonyms": [SYNTH_ALIAS, SYNTH_AMBIG_ALIAS],
    }
    r._seed[SYNTH_DISEASE_ALT] = {
        "id": SYNTH_DISEASE_ALT,
        "type": "disease",
        "name": "synthetic fixture condition B",
        "synonyms": [SYNTH_AMBIG_ALIAS],
    }
    r._get_cache.pop(SYNTH_DISEASE, None)
    r._get_cache.pop(SYNTH_DISEASE_ALT, None)
    return r


@pytest.fixture(scope="module")
def views(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("kan274_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=["open_core"])
    return out / "views"


def _write_v04_entry(
    root: Path,
    paper_id: str,
    *,
    contexts: list[dict[str, Any]],
    claims: list[dict[str, Any]],
    models: list[dict[str, Any]] | None = None,
    experiments: list[dict[str, Any]] | None = None,
) -> Path:
    pdir = root / paper_id
    pdir.mkdir(parents=True, exist_ok=True)
    paper = {
        "schema_version": "0.4",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "paper_id": paper_id,
        "pmcid": paper_id,
        "title": f"Synthetic KAN-274 paper {paper_id}",
        "year": 2026,
        "journal": "Synthetic Biology Journal",
        "kind": "research",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {"contributor": "kan274-test", "agent": "a4b", "model": "none"},
    }
    exps = experiments if experiments is not None else [
        {
            "experiment_id": f"e_{ctx['context_id']}",
            "locator": "Results",
            "assay": RNA_SEQ,
            "design": "case_control",
            "context_id": ctx["context_id"],
            "reported_n": 6,
            "reported_unit": "donor",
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
    taxon: str = HUMAN,
    model_id: str | None = None,
    anatomy: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "context_id": cid,
        "taxon": taxon,
        "anatomy": anatomy if anatomy is not None else [],
        "cell_type": [],
        "model_system": "human_in_vivo" if taxon == HUMAN else "animal_in_vivo",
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
    backed_by: list[str] | None = None,
    quote: str = "Synthetic sentence verifying the finding in the manuscript text.",
    asserted_strength: str = "associational",
    comparison: dict[str, Any] | None = None,
) -> dict[str, Any]:
    c: dict[str, Any] = {
        "claim_id": claim_id,
        "claim_kind": "biological",
        "subject": subject,
        "predicate": predicate,
        "object": obj,
        "direction": direction,
        "context_id": context_id,
        "backed_by": backed_by or [f"e_{context_id}"],
        "claim_type": "qualitative_result",
        "asserted_strength": asserted_strength,
        "author_certainty": "demonstrated",
        "significance": "significant",
        "rests_on": "text",
        "locator": {"section": "Results", "quote": quote},
    }
    if comparison is not None:
        c["comparison"] = comparison
    return c


# 1. Verified disease synonyms & Registry.resolve_disease_label


@pytest.mark.parametrize(
    "query, expected_id",
    [
        ("MASLD", "MONDO:0013209"),
        ("NAFLD", "MONDO:0013209"),
        ("MASH", "MONDO:0007027"),
        ("NASH", "MONDO:0007027"),
        ("ccRCC", "MONDO:0005005"),
        ("pseudorabies virus infection", "MONDO:0005932"),
        ("SARS-CoV-2 infection", "MONDO:0100096"),
        ("COVID19", "MONDO:0100096"),
        ("obesity", "MONDO:0011122"),
        ("Parkinson's disease", "MONDO:0005180"),
        ("T cell lymphoma", "MONDO:0015760"),
        ("lung_cancer", "MONDO:0008903"),
        ("colon_cancer", "MONDO:0021063"),
        ("pancreatic_cancer", "MONDO:0009831"),
        ("UNRESOLVED:MASLD", "MONDO:0013209"),
        ("MONDO:0013209", "MONDO:0013209"),
        ("MONDO_0013209", "MONDO:0013209"),
    ],
)
def test_resolve_disease_label_maps_verified_synonyms_and_aliases(reg: Registry, query: str, expected_id: str) -> None:
    term = reg.resolve_disease_label(query)
    assert term is not None and term["id"] == expected_id
    if not query.startswith(("UNRESOLVED:", "MONDO_")) and "_" not in query:
        hits = [h["id"] for h in reg.lookup(query, kind="disease", limit=1)]
        assert hits == [expected_id]


@pytest.mark.parametrize(
    "negative",
    [
        "",
        "   ",
        "healthy",
        "Healthy",
        "normal",
        "control",
        "controls",
        "wild-type",
        "wildtype",
        "wild type",
        "WT",
        "none",
        "null",
        "N/A",
        "uninfected",
        "non-diseased",
        "non diseased",
        "disease-free",
        "naive",
        "mock",
        "vehicle",
        "untreated",
        "sham",
        "baseline",
        "unknown",
        "UNRESOLVED:healthy",
        "UNRESOLVED:control",
        "UNRESOLVED:wild-type",
    ],
)
def test_negative_control_labels_never_resolve_to_any_disease(reg: Registry, negative: str) -> None:
    assert is_non_disease_state_label(negative) is True
    assert reg.resolve_disease_label(negative) is None


@pytest.mark.parametrize(
    "unresolvable",
    [
        "hepatoma",  # matches both human MONDO:0007256 and non-human animal MONDO:1015242
        SYNTH_AMBIG_ALIAS,  # synthetic tie between SYNTH_DISEASE and SYNTH_DISEASE_ALT
        "PCV2 infection",
        "hepatocellular carcinoma with MASH",
        "DOID:9999999",
        "MONDO:999999999",
    ],
)
def test_ambiguous_or_absent_disease_labels_return_none(reg: Registry, unresolvable: str) -> None:
    assert reg.resolve_disease_label(unresolvable) is None


@pytest.mark.parametrize(
    "rejected",
    [
        # MONDO RELATED synonyms (not EXACT) must never auto-resolve
        "betacoronavirus",
        "beta-CoV",
        "β-coronavirus",
        "PRV",
        "hypernephroma",
        "adenoma sebaceum",
        "familial multiple polyposis",
        "clear-cell metastatic renal cell carcinoma",
        "read",
        "lm",
        "sturdy",
        # MAFLD has distinct clinical criteria from NAFLD/MASLD
        "MAFLD",
        "metabolic dysfunction-associated fatty liver disease",
        # Substrings of seed disease names must never match (exact match only)
        "steatotic liver",
        "fixture condition",
        # Uncurated short tokens (all-caps, lowercase, mixed-case, and English words) must never auto-link
        "FAP",
        "fap",
        "Fap",
        "FAp",
        "tsc",
        "nsclc",
        "kirc",
        "all",
        "was",
        "UNRESOLVED: fap",
        "MM",
        "BRCA",
        # N4 / M1: AMBIGUOUS and NON_HUMAN MONDO EXACT synonyms must not resolve
        "astrocytoma",
        "demodectic mange",
        "red mange",
    ],
)
def test_related_synonyms_mafld_substrings_and_short_abbrevs_never_resolve(reg: Registry, rejected: str) -> None:
    assert reg.resolve_disease_label(rejected) is None


def test_short_token_guard_case_insensitive_and_canonical_names_exempted(
    reg: Registry, tmp_path: Path
) -> None:
    # Lower/mixed-case short tokens <= 5 letters are flagged as short abbreviations and blocked
    for tok in ("fap", "Fap", "FAp", "tsc", "nsclc", "kirc", "all", "was", "UNRESOLVED: fap"):
        assert is_short_disease_abbreviation(tok) is True
        assert reg.resolve_disease_label(tok) is None
    assert is_short_disease_abbreviation("NF1") is False

    # Genuine canonical MONDO disease names <= 5 letters (e.g. AIDS, CADDS) are exempted and resolve
    for canonical, expected_id in (("AIDS", "MONDO:0012268"), ("aids", "MONDO:0012268"), ("CADDS", "MONDO:0018247"), ("cadds", "MONDO:0018247")):
        term = reg.resolve_disease_label(canonical)
        assert term is not None and term["id"] == expected_id

    # Checker emits ambiguous_disease_abbreviation (not unlinked_disease_state) for lowercase short tokens,
    # and unlinked_disease_state for canonical names like AIDS/CADDS.
    quote = "Patients had fap, all, AIDS, or CADDS."
    text_file = tmp_path / "paper.txt"
    text_file.write_text(quote + "\n", encoding="utf-8")
    contexts = [
        _ctx("fap_low", {"kind": "disease", "label": "fap"}),
        _ctx("all_low", {"kind": "disease", "label": "all"}),
        _ctx("aids_ctx", {"kind": "disease", "label": "AIDS"}),
        _ctx("cadds_ctx", {"kind": "disease", "label": "CADDS"}),
    ]
    claims = [
        _bio_claim(
            f"c0{i}",
            {"kind": "measured_outcome", "label": f"signal {i}"},
            "occurs_in",
            {"kind": "pathway_or_process", "label": "immune response"},
            "present",
            ctx["context_id"],
            quote=quote,
        )
        for i, ctx in enumerate(contexts, start=1)
    ]
    entry_dir = _write_v04_entry(tmp_path / "n1_check", "PMC9927405", contexts=contexts, claims=claims)
    out = check_entry(entry_dir, text_file=text_file, fetch=False)
    assert out["result"] == "passed"
    assert out["errors"] == []
    by_ctx = {m["claim_id"]: m for m in out["marks"]}
    assert by_ctx["context:fap_low"]["mark"] == "ambiguous_disease_abbreviation"
    assert "MONDO:0021055" in by_ctx["context:fap_low"]["sentence"]
    assert by_ctx["context:all_low"]["mark"] == "ambiguous_disease_abbreviation"
    assert by_ctx["context:aids_ctx"]["mark"] == "unlinked_disease_state"
    assert "MONDO:0012268" in by_ctx["context:aids_ctx"]["sentence"]
    assert by_ctx["context:cadds_ctx"]["mark"] == "unlinked_disease_state"
    assert "MONDO:0018247" in by_ctx["context:cadds_ctx"]["sentence"]


def test_mondo_exact_synonyms_m1_filtering_and_pinned_sha256(reg: Registry) -> None:
    # M1: DEPRECATED kept ("Grawitz tumor" -> ccRCC), AMBIGUOUS/NON_HUMAN dropped
    for dep in ("Grawitz tumor", "Grawitz tumour"):
        term = reg.resolve_disease_label(dep)
        assert term is not None and term["id"] == "MONDO:0005005"
    for dropped in ("astrocytoma", "demodectic mange", "red mange"):
        assert reg.resolve_disease_label(dropped) is None

    syn_path = REPO_ROOT / "registry" / MONDO_EXACT_SYNONYMS
    got_sha = hashlib.sha256(syn_path.read_bytes()).hexdigest()
    manifest = yaml.safe_load((REPO_ROOT / "registry" / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    assert got_sha == MONDO_EXACT_SYNONYMS_SHA256
    assert manifest["mondo_exact_synonyms"]["sha256"] == MONDO_EXACT_SYNONYMS_SHA256
    assert manifest["mondo_exact_synonyms"]["file"] == MONDO_EXACT_SYNONYMS

    with gzip.open(syn_path, "rt", encoding="utf-8") as f:
        header = f.readline().rstrip("\n").split("\t")
        assert header == ["id", "synonym"]
        pairs = {tuple(line.rstrip("\n").split("\t", 1)) for line in f}
    assert ("MONDO:0005005", "grawitz tumor") in pairs
    assert ("MONDO:0019781", "astrocytoma") not in pairs
    assert ("MONDO:0017280", "demodectic mange") not in pairs
    assert ("MONDO:0017280", "red mange") not in pairs


def test_mondo_exact_synonyms_fails_loudly_on_missing_symlink_or_hash_mismatch(
    tmp_path: Path,
) -> None:
    real_syn = REPO_ROOT / "registry" / MONDO_EXACT_SYNONYMS

    # 1. Direct lookup failure when _registry_dir has missing, symlinked, or tampered TSV
    r = Registry.load(REPO_ROOT)
    try:
        empty_dir = tmp_path / "empty_reg"
        empty_dir.mkdir()
        r._registry_dir = empty_dir
        r._mondo_exact_synonyms_cache = None
        with pytest.raises(FileNotFoundError, match=MONDO_EXACT_SYNONYMS):
            r.resolve_disease_label("Parkinson's disease")

        symlink_dir = tmp_path / "symlink_reg"
        symlink_dir.mkdir()
        (symlink_dir / MONDO_EXACT_SYNONYMS).symlink_to(real_syn)
        r._registry_dir = symlink_dir
        r._mondo_exact_synonyms_cache = None
        with pytest.raises(RuntimeError, match="symlink"):
            r.resolve_disease_label("Parkinson's disease")

        bad_hash_dir = tmp_path / "bad_hash_reg"
        bad_hash_dir.mkdir()
        with gzip.open(bad_hash_dir / MONDO_EXACT_SYNONYMS, "wt", encoding="utf-8") as f:
            f.write("id\tsynonym\nMONDO:0005180\tparkinson's disease\n")
        r._registry_dir = bad_hash_dir
        r._mondo_exact_synonyms_cache = None
        with pytest.raises(RuntimeError, match="sha256"):
            r.resolve_disease_label("Parkinson's disease")
    finally:
        r.close()

    # 2. Registry.load() itself fails loudly when manifest pins mondo_exact_synonyms
    for mode in ("missing", "symlink", "mismatch"):
        repo_copy = tmp_path / f"repo_{mode}"
        reg_copy = repo_copy / "registry"
        reg_copy.mkdir(parents=True)
        for p in (REPO_ROOT / "registry").iterdir():
            if p.is_file() and p.name != MONDO_EXACT_SYNONYMS:
                shutil.copy(p, reg_copy / p.name)
        shutil.copytree(REPO_ROOT / "registry" / "species", reg_copy / "species")
        target = reg_copy / MONDO_EXACT_SYNONYMS
        if mode == "missing":
            with pytest.raises(FileNotFoundError, match=MONDO_EXACT_SYNONYMS):
                Registry.load(repo_copy)
        elif mode == "symlink":
            target.symlink_to(real_syn)
            with pytest.raises(RuntimeError, match="symlink"):
                Registry.load(repo_copy)
        else:
            with gzip.open(target, "wt", encoding="utf-8") as f:
                f.write("id\tsynonym\nMONDO:0005180\tparkinson's disease\n")
            with pytest.raises(RuntimeError, match="sha256"):
                Registry.load(repo_copy)


def test_build_mondo_exact_synonyms_builder_filters_m1_and_fails_loudly(tmp_path: Path) -> None:
    import scripts.build_mondo_exact_synonyms as builder

    obo = tmp_path / "mondo_test.obo"
    obo.write_text(
        "\n".join([
            "format-version: 1.2",
            "",
            "[Term]",
            "id: MONDO:0005005",
            "name: clear cell renal carcinoma",
            'synonym: "clear cell renal carcinoma" EXACT []',
            'synonym: "Grawitz tumor" EXACT DEPRECATED [NCIT:C4033]',
            'synonym: "hypernephroma" RELATED []',
            "",
            "[Term]",
            "id: MONDO:0019781",
            "name: astrocytoma (excluding glioblastoma)",
            'synonym: "astrocytoma" EXACT AMBIGUOUS [NCIT:C60781]',
            "",
            "[Term]",
            "id: MONDO:0017280",
            "name: demodicidosis",
            'synonym: "demodectic mange" EXACT NON_HUMAN []',
            'synonym: "Demodex caused disease or disorder" EXACT []',
            "",
            "[Term]",
            "id: MONDO:0099999",
            "name: obsolete term",
            "is_obsolete: true",
            'synonym: "obsolete alias" EXACT []',
            "",
        ]),
        encoding="utf-8",
    )
    out_gz = tmp_path / "out.tsv.gz"
    summary = builder.build_mondo_exact_synonyms(obo, out_gz)
    assert summary["pairs"] == 2
    assert summary["dropped_by_type"] == {"AMBIGUOUS": 1, "NON_HUMAN": 1}
    with gzip.open(out_gz, "rt", encoding="utf-8") as f:
        lines = f.read().splitlines()
    assert lines == [
        "id\tsynonym",
        "MONDO:0005005\tgrawitz tumor",
        "MONDO:0017280\tdemodex caused disease or disorder",
    ]
    with pytest.raises(RuntimeError, match="sha256"):
        builder.build_mondo_exact_synonyms(obo, out_gz, expected_obo_sha256="0" * 64)
    sym_obo = tmp_path / "sym.obo"
    sym_obo.symlink_to(obo)
    with pytest.raises(RuntimeError, match="symlink"):
        builder.build_mondo_exact_synonyms(sym_obo, out_gz)
    with pytest.raises(FileNotFoundError):
        builder.build_mondo_exact_synonyms(tmp_path / "missing.obo", out_gz)


def test_seeded_disease_terms_preserve_mondo_release_source(reg: Registry) -> None:
    for tid in ("MONDO:0013209", "MONDO:0005005", "MONDO:0005932", "MONDO:0100096"):
        term = reg.get(tid)
        assert term is not None
        assert term.get("source") == "mondo releases/2026-12-01"


def test_short_disease_abbreviations_emit_advisory_mark_and_never_auto_link(
    reg: Registry, views: Path, tmp_path: Path
) -> None:
    assert is_short_disease_abbreviation("FAP") is True
    assert is_short_disease_abbreviation("MM") is True
    assert is_short_disease_abbreviation("BRCA") is True
    assert is_short_disease_abbreviation("PRV") is True
    assert is_short_disease_abbreviation("MASLD") is True

    quote = "Samples were collected from patients with FAP and from animals challenged with PRV or betacoronavirus."
    text_file = tmp_path / "paper.txt"
    text_file.write_text(quote + "\n", encoding="utf-8")

    contexts = [
        _ctx("fap_ctx", {"kind": "disease", "label": "FAP"}),
        _ctx("mm_ctx", {"kind": "disease", "label": "MM"}),
        _ctx("prv_ctx", {"kind": "disease", "label": "PRV"}),
        _ctx("beta_ctx", {"kind": "disease", "label": "betacoronavirus"}),
    ]
    claims = [
        _bio_claim(
            f"c0{i}",
            {"kind": "measured_outcome", "label": f"signal {i}"},
            "occurs_in",
            {"kind": "pathway_or_process", "label": "immune response"},
            "present",
            ctx["context_id"],
            quote=quote,
        )
        for i, ctx in enumerate(contexts, start=1)
    ]
    entry_dir = _write_v04_entry(tmp_path / "abbrev", "PMC9927404", contexts=contexts, claims=claims)
    out = check_entry(entry_dir, text_file=text_file, fetch=False)
    assert out["result"] == "passed"
    assert out["errors"] == []
    # RELATED-only terms (PRV, betacoronavirus) produce zero marks
    by_ctx = {m["claim_id"]: m for m in out["marks"]}
    assert "context:prv_ctx" not in by_ctx
    assert "context:beta_ctx" not in by_ctx
    # Short all-caps MONDO EXACT abbreviations (FAP, MM) get advisory abbreviation marks, never auto-link
    assert by_ctx["context:fap_ctx"]["mark"] == "ambiguous_disease_abbreviation"
    assert "MONDO:0021055" in by_ctx["context:fap_ctx"]["sentence"]
    assert by_ctx["context:mm_ctx"]["mark"] == "ambiguous_disease_abbreviation"
    assert [m for m in out["marks"] if m["mark"] == "unlinked_disease_state"] == []


# 2. Non-blocking MARK in paper_check_v02 for bare resolvable context.disease_state labels


def test_paper_check_emits_non_blocking_mark_for_bare_resolvable_disease_state(tmp_path: Path) -> None:
    quote = "Liver transcripts were altered in patients with MASLD compared to healthy controls."
    text_file = tmp_path / "paper.txt"
    text_file.write_text(quote + "\n", encoding="utf-8")

    # Bare label without id -> passes with non-blocking unlinked_disease_state MARK
    bare_dir = _write_v04_entry(
        tmp_path / "bare",
        "PMC9927401",
        contexts=[_ctx("masld_ctx", {"kind": "disease", "label": "MASLD"})],
        claims=[
            _bio_claim(
                "c01",
                {"kind": "measured_outcome", "label": "liver transcript score"},
                "differs_between",
                {"kind": "disease", "label": "MASLD"},
                "increase",
                "masld_ctx",
                quote=quote,
                comparison={"type": "two_group", "comparator": {"label": "healthy controls"}},
            )
        ],
    )
    out_bare = check_entry(bare_dir, text_file=text_file, fetch=False)
    assert out_bare["result"] == "passed"
    assert out_bare["errors"] == []
    ds_marks = [m for m in out_bare["marks"] if m["mark"] == "unlinked_disease_state"]
    assert len(ds_marks) == 1
    assert ds_marks[0]["claim_id"] == "context:masld_ctx"
    assert "MONDO:0013209" in ds_marks[0]["sentence"]
    assert "MASLD" in ds_marks[0]["sentence"]

    # Same entry WITH id: MONDO:0013209 -> passes with zero marks
    linked_dir = _write_v04_entry(
        tmp_path / "linked",
        "PMC9927402",
        contexts=[_ctx("masld_ctx", {"kind": "disease", "id": "MONDO:0013209", "label": "MASLD"})],
        claims=[
            _bio_claim(
                "c01",
                {"kind": "measured_outcome", "label": "liver transcript score"},
                "differs_between",
                {"kind": "disease", "id": "MONDO:0013209", "label": "MASLD"},
                "increase",
                "masld_ctx",
                quote=quote,
                comparison={"type": "two_group", "comparator": {"label": "healthy controls"}},
            )
        ],
    )
    out_linked = check_entry(linked_dir, text_file=text_file, fetch=False)
    assert out_linked["result"] == "passed"
    assert out_linked["errors"] == []
    assert [m for m in out_linked["marks"] if m["mark"] == "unlinked_disease_state"] == []


def test_paper_check_emits_no_mark_for_healthy_negative_controls_or_ambiguous_labels(tmp_path: Path) -> None:
    quote = "Baseline transcripts were measured across control and cohort samples."
    text_file = tmp_path / "paper.txt"
    text_file.write_text(quote + "\n", encoding="utf-8")
    contexts = [
        _ctx("c_healthy", "healthy"),
        _ctx("c_null", None),
        _ctx("c_control_lbl", {"kind": "disease", "label": "control"}),
        _ctx("c_wt_lbl", {"kind": "disease", "label": "wild-type"}),
        _ctx("c_ambig", {"kind": "disease", "label": "hepatoma"}),
        _ctx("c_absent", {"kind": "disease", "label": "PCV2 infection"}),
    ]
    claims = [
        _bio_claim(
            f"c0{i}",
            {"kind": "measured_outcome", "label": f"metric {i}"},
            "occurs_in",
            {"kind": "pathway_or_process", "label": "baseline metabolism"},
            "present",
            ctx["context_id"],
            quote=quote,
        )
        for i, ctx in enumerate(contexts, start=1)
    ]
    entry_dir = _write_v04_entry(tmp_path / "neg", "PMC9927403", contexts=contexts, claims=claims)
    out = check_entry(entry_dir, text_file=text_file, fetch=False)
    assert out["result"] == "passed"
    assert out["errors"] == []
    assert [m for m in out["marks"] if m["mark"] == "unlinked_disease_state"] == []


# 3. Graded context.disease_state linking onto Open Targets disease views


def test_graded_disease_state_linking_keeps_contextual_grade_separate_from_direct_causal(
    reg: Registry, views: Path, tmp_path: Path
) -> None:
    papers_root = tmp_path / "papers"
    model = {
        "model_id": "m_ko",
        "taxon": MOUSE,
        "perturbations": [
            {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_MOUSE_B, "label": "Synth_b"}}
        ],
        "delivery": {"mode": "germline"},
        "models_disease": [
            {
                "disease": {"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME},
                "quote": "Synth_b knockout mice model synthetic fixture condition A.",
            }
        ],
    }
    contexts = [
        _ctx("ko_ctx", None, taxon=MOUSE, model_id="m_ko", anatomy=[{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}]),
        _ctx("direct_ds_ctx", {"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME}),
        _ctx("alias_ds_ctx", {"kind": "disease", "label": SYNTH_ALIAS}),
    ]
    experiments = [
        {
            "experiment_id": "e_ko_ctx",
            "locator": "Results",
            "assay": RNA_SEQ,
            "design": "controlled_laboratory_experiment",
            "context_id": "ko_ctx",
            "variable": {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_MOUSE_B, "label": "Synth_b"}},
            "reported_n": 6,
            "reported_unit": "animal",
            "data_availability": {"kind": "not_deposited"},
        },
        {
            "experiment_id": "e_direct_ds_ctx",
            "locator": "Results",
            "assay": RNA_SEQ,
            "design": "case_control",
            "context_id": "direct_ds_ctx",
            "reported_n": 10,
            "reported_unit": "donor",
            "data_availability": {"kind": "not_deposited"},
        },
        {
            "experiment_id": "e_alias_ds_ctx",
            "locator": "Results",
            "assay": RNA_SEQ,
            "design": "case_control",
            "context_id": "alias_ds_ctx",
            "reported_n": 8,
            "reported_unit": "donor",
            "data_availability": {"kind": "not_deposited"},
        },
    ]
    claims = [
        # Direct disease-gene perturbation via models_disease
        _bio_claim(
            "c01",
            {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_MOUSE_B, "label": "Synth_b"}},
            "increases",
            {"kind": "measured_outcome", "label": "synthetic pathway score"},
            "increase",
            "ko_ctx",
            asserted_strength="causal",
            comparison={"type": "two_group", "comparator": {"label": "wild-type littermates"}},
        ),
        # Contextual claim with direct MONDO disease_state (no Open Targets gene on either end)
        _bio_claim(
            "c02",
            {"kind": "measured_outcome", "label": "serum marker X"},
            "differs_between",
            {"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME},
            "increase",
            "direct_ds_ctx",
            quote="UNIQUE_QUOTE_TOKEN_NOT_FOR_MAP serum marker X differed in synthetic fixture condition A.",
            comparison={"type": "two_group", "comparator": {"label": "healthy donors"}},
        ),
        # Contextual claim with unlinked alias label resolving unambiguously to SYNTH_DISEASE
        _bio_claim(
            "c03",
            {"kind": "measured_outcome", "label": "serum marker Y"},
            "differs_between",
            {"kind": "disease", "label": SYNTH_ALIAS},
            "decrease",
            "alias_ds_ctx",
            comparison={"type": "two_group", "comparator": {"label": "healthy donors"}},
        ),
    ]
    _write_v04_entry(papers_root, "PMC9927410", models=[model], contexts=contexts, experiments=experiments, claims=claims)

    v = disease_view(SYNTH_DISEASE, papers_root, views, layer="open_core", reg=reg)

    # Direct causal perturbation link stays clean and uninflated
    assert v["n_claims_linked"] == 1
    assert v["n_claims_linked_exact"] == 1
    assert v["n_claims_linked_resolved_label"] == 0
    assert v["disease_values_seen"][SYNTH_DISEASE] == 3
    assert f"UNRESOLVED:{SYNTH_ALIAS}" not in v["disease_values_seen"]
    assert {lk["claim_id"] for lk in v["links"]} == {"PMC9927410.c01"}
    assert [r["claim_ids"] for r in v["parts"]["tissues_affected"]["rows"]] == [["PMC9927410.c01"]]

    # Contextual disease_state links carry their own explicit lower/contextual grade
    assert v["n_claims_disease_context"] == 2
    ctx_by_id = {lk["claim_id"]: lk for lk in v["disease_context_links"]}
    assert set(ctx_by_id) == {"PMC9927410.c02", "PMC9927410.c03"}
    assert "PMC9927410.c01" not in ctx_by_id

    c02 = ctx_by_id["PMC9927410.c02"]
    assert c02["link_type"] == DISEASE_CONTEXT_LINK_TYPE
    assert c02["grade"] == DISEASE_CONTEXT_GRADE
    assert c02["disease_match"] == DISEASE_MATCH
    assert c02["matched_label"] is None
    assert c02["status"] == "proposed"

    c03 = ctx_by_id["PMC9927410.c03"]
    assert c03["link_type"] == DISEASE_CONTEXT_LINK_TYPE
    assert c03["grade"] == DISEASE_CONTEXT_GRADE
    assert c03["disease_match"] == DISEASE_MATCH_ALIAS
    assert c03["matched_label"] == SYNTH_ALIAS

    rendered_txt = render_disease_view(v)
    assert DISEASE_CONTEXT_GRADE in rendered_txt
    assert "2." in rendered_txt or ": 2." in rendered_txt

    # Export to site JSON, validate against site_export.schema.json, render static disease page + web/build.py
    export_dir = tmp_path / "export"
    export_site_data([SYNTH_DISEASE], papers_root, views, export_dir, include_share_alike=False, reg=reg)
    d_doc = json.loads((export_dir / f"{SYNTH_DISEASE_RAW}.json").read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    assert list(jsonschema.Draft202012Validator(schema).iter_errors(d_doc)) == []

    # Direct causal count stays 1; disease_context_claims are explicitly separated
    assert d_doc["stats"]["claims_from_papers"] == 1
    assert len(d_doc["disease_context_claims"]) == 2
    dc_by_id = {c["claim_id"]: c for c in d_doc["disease_context_claims"]}
    assert dc_by_id["PMC9927410.c02"]["grade"] == DISEASE_CONTEXT_GRADE
    assert dc_by_id["PMC9927410.c02"]["grade_label"] == "disease context (context.disease_state)"
    assert dc_by_id["PMC9927410.c02"]["disease_match"] == "exact_id"
    assert dc_by_id["PMC9927410.c03"]["disease_match"] == "resolved_label"
    assert dc_by_id["PMC9927410.c03"]["matched_label"] == SYNTH_ALIAS

    disease_html = render_disease_page(d_doc)
    assert 'id="disease-context"' in disease_html
    assert "disease context (context.disease_state)" in disease_html
    assert "resolved canonical disease alias" in disease_html
    assert SYNTH_ALIAS in disease_html

    # web/build.py end-to-end rendering
    raw_extracted = web_build._extract_disease_context_claims([d_doc])
    assert any(c.get("quote") and "UNIQUE_QUOTE_TOKEN_NOT_FOR_MAP" in c["quote"] for c in d_doc["claims"])
    assert all("UNIQUE_QUOTE_TOKEN_NOT_FOR_MAP" not in row["sentence"] for row in raw_extracted)
    site_out = tmp_path / "site_out"
    web_build.build_first_slice(export_dir, site_out, repo_root=REPO_ROOT)
    checked = web_build.load_checked_export(export_dir, REPO_ROOT)
    assert checked["counts"]["claims_on_exported_pages"] == 1
    assert len(checked["disease_context_claims"]) == 2
    diseases_html = (site_out / "desk" / "index.html").read_text(encoding="utf-8")
    assert "1 claim linked" in diseases_html
    assert "2 disease-context claims" in diseases_html
    map_html = (site_out / "map" / "index.html").read_text(encoding="utf-8")
    assert 'id="disease-context-claims"' in map_html
    assert "disease context (context.disease_state)" in map_html
    # Map renders the generated sentence, never the raw manuscript quote
    assert "UNIQUE_QUOTE_TOKEN_NOT_FOR_MAP" not in map_html
    assert all("UNIQUE_QUOTE_TOKEN_NOT_FOR_MAP" not in row["sentence"] for row in checked["disease_context_claims"])


def test_disease_view_negative_controls_yield_zero_links(reg: Registry, views: Path, tmp_path: Path) -> None:
    papers_root = tmp_path / "papers"
    negative_states = [
        ("c_none", None),
        ("c_healthy", "healthy"),
        ("c_normal", {"kind": "disease", "label": "normal"}),
        ("c_control", {"kind": "disease", "label": "control"}),
        ("c_wt", {"kind": "disease", "label": "wild-type"}),
        ("c_uninfected", {"kind": "disease", "label": "uninfected"}),
        ("c_nondis", {"kind": "disease", "label": "non-diseased"}),
        ("c_none_lbl", {"kind": "disease", "label": "none"}),
        ("c_ambig", {"kind": "disease", "label": SYNTH_AMBIG_ALIAS}),
        ("c_other", {"kind": "disease", "id": SYNTH_DISEASE_ALT, "label": "synthetic fixture condition B"}),
        ("c_subtype", {"kind": "disease", "id": SUBTYPE_DISEASE, "label": "tuberous sclerosis 1"}),
    ]
    contexts = [_ctx(cid, state) for cid, state in negative_states]
    claims = [
        _bio_claim(
            f"c{i:02d}",
            {"kind": "rna", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"},
            "differs_between",
            {"kind": "measured_outcome", "label": f"outcome {i}"},
            "increase",
            cid,
            comparison={"type": "two_group", "comparator": {"label": "baseline"}},
        )
        for i, (cid, _) in enumerate(negative_states, start=1)
    ]
    _write_v04_entry(papers_root, "PMC9927411", contexts=contexts, claims=claims)

    v = disease_view(SYNTH_DISEASE, papers_root, views, layer="open_core", reg=reg)
    assert v["links"] == []
    assert v["disease_context_links"] == []
    assert v["n_claims_linked"] == 0
    assert v["n_claims_observed"] == 0
    assert v["n_claims_disease_context"] == 0
    assert v["n_claims_recording_disease"] == 0
    # Negative-control states must be recorded as without_disease, never linked
    without_ids = {c["claim_id"] for c in v["claims_without_disease"]}
    for i in range(1, 9):
        assert f"PMC9927411.c{i:02d}" in without_ids


def test_alias_resolved_disease_state_links_gene_observation_with_resolved_label_match(
    reg: Registry, views: Path, tmp_path: Path
) -> None:
    papers_root = tmp_path / "papers"
    contexts = [_ctx("alias_obs", {"kind": "disease", "label": SYNTH_ALIAS})]
    claims = [
        _bio_claim(
            "c01",
            {"kind": "rna", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"},
            "differs_between",
            {"kind": "disease", "label": SYNTH_ALIAS},
            "increase",
            "alias_obs",
            comparison={"type": "two_group", "comparator": {"label": "healthy donors"}},
        )
    ]
    _write_v04_entry(papers_root, "PMC9927412", contexts=contexts, claims=claims)

    v = disease_view(SYNTH_DISEASE, papers_root, views, layer="open_core", reg=reg)
    assert v["n_claims_observed"] == 1
    assert v["n_claims_disease_context"] == 0
    assert v["disease_context_links"] == []
    assert all(lk["disease_match"] == DISEASE_MATCH_ALIAS for lk in v["links"])

    export_dir = tmp_path / "export"
    export_site_data([SYNTH_DISEASE], papers_root, views, export_dir, include_share_alike=False, reg=reg)
    d_doc = json.loads((export_dir / f"{SYNTH_DISEASE_RAW}.json").read_text(encoding="utf-8"))
    assert "disease_context_claims" not in d_doc
    # N2: resolved_label-only links are excluded from coverage.genes_with_claims and stats.tissues_and_cell_types
    assert d_doc["coverage"]["genes_with_claims"] == 0
    assert d_doc["stats"]["claims_from_papers"] == 0
    assert d_doc["stats"]["tissues_and_cell_types"] == 0
    gene_links = [lc for g in d_doc["genes"] for lc in g["linked_claims"]]
    assert len(gene_links) == 1
    assert gene_links[0]["disease_match"] == "resolved_label"
    assert gene_links[0]["disease_match_label"] == "resolved canonical disease alias"
    assert any(e.get("disease_match") == "resolved_label" for e in d_doc["map"]["edges"] if e["kind"] == "claim")
    obs_edges = web_build._extract_observed_disease_edges([d_doc])
    assert len(obs_edges) == 1 and obs_edges[0]["disease_match"] == "resolved_label"
    page_html = render_disease_page(d_doc)
    assert "resolved alias" in page_html
    schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    assert list(jsonschema.Draft202012Validator(schema).iter_errors(d_doc)) == []


def test_alias_resolved_subject_perturbation_preserves_resolved_label_grade_on_tissue_and_export(
    reg: Registry, views: Path, tmp_path: Path
) -> None:
    papers_root = tmp_path / "papers"
    ko = {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_MOUSE_B, "label": "Synth_b"}}
    contexts = [
        _ctx(
            "cond_alias",
            {"kind": "disease", "label": SYNTH_ALIAS},
            taxon=MOUSE,
            anatomy=[{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}],
        ),
    ]
    experiments = [
        {
            "experiment_id": "e_cond_alias",
            "locator": "Results",
            "assay": RNA_SEQ,
            "design": "controlled_laboratory_experiment",
            "context_id": "cond_alias",
            "variable": {**ko, "delivery": {"mode": "in_culture"}},
            "reported_n": 6,
            "reported_unit": "animal",
            "data_availability": {"kind": "not_deposited"},
        }
    ]
    claims = [
        _bio_claim(
            "c01",
            ko,
            "increases",
            {"kind": "measured_outcome", "label": "synthetic pathway score"},
            "increase",
            "cond_alias",
            asserted_strength="causal",
            comparison={"type": "two_group", "comparator": {"label": "wild-type littermates"}},
        ),
        {
            "claim_id": "c02",
            "claim_kind": "biological",
            "subject": {"kind": "gene", "id": SYNTH_MOUSE_B, "label": "Synth_b"},
            "predicate": "associated_with",
            "object": {"kind": "anatomy", "id": KIDNEY, "label": "kidney"},
            "direction": "not_stated",
            "context_id": "cond_alias",
            "backed_by": ["e_cond_alias"],
            "claim_type": "open_question",
            "asserted_strength": "associational",
            "author_certainty": "speculated",
            "rests_on": "text",
            "locator": {"section": "Discussion", "quote": "Whether this gene alters kidney progression remains open."},
        },
    ]
    _write_v04_entry(papers_root, "PMC9927413", contexts=contexts, experiments=experiments, claims=claims)

    v = disease_view(SYNTH_DISEASE, papers_root, views, layer="open_core", reg=reg)
    assert v["n_claims_linked"] == 1
    assert v["n_claims_linked_exact"] == 0
    assert v["n_claims_linked_resolved_label"] == 1
    assert [oq["claim_id"] for oq in v["open_questions"]] == ["PMC9927413.c02"]

    tissue_rows = v["parts"]["tissues_affected"]["rows"]
    assert len(tissue_rows) == 1
    assert tissue_rows[0]["claim_ids"] == ["PMC9927413.c01"]
    assert tissue_rows[0]["disease_match"] == DISEASE_MATCH_ALIAS

    export_dir = tmp_path / "export"
    export_site_data([SYNTH_DISEASE], papers_root, views, export_dir, include_share_alike=False, reg=reg)
    d_doc = json.loads((export_dir / f"{SYNTH_DISEASE_RAW}.json").read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    assert list(jsonschema.Draft202012Validator(schema).iter_errors(d_doc)) == []

    # Label-resolved links do not inflate exact-ID counts and keep their grade in export & HTML
    assert d_doc["stats"]["claims_from_papers"] == 0
    assert d_doc["coverage"]["genes_with_claims"] == 0
    assert d_doc["stats"]["tissues_and_cell_types"] == 0
    assert d_doc["tissues"]["tissue"]["affected"][0]["disease_match"] == "resolved_label"
    assert d_doc["tissues"]["tissue"]["affected"][0]["disease_match_label"] == "resolved canonical disease alias"
    assert d_doc["regulation"][0]["disease_match"] == "resolved_label"
    assert d_doc["regulation"][0]["disease_match_label"] == "resolved canonical disease alias"
    assert all(e.get("disease_match") == "resolved_label" for e in d_doc["map"]["edges"] if e["kind"] == "claim")
    gene_links = [lc for g in d_doc["genes"] for lc in g["linked_claims"]]
    assert len(gene_links) == 1
    assert gene_links[0]["disease_match"] == "resolved_label"
    page_html = render_disease_page(d_doc)
    assert page_html.count("resolved alias") >= 3
    visible = re.sub(r"<[^>]+>", " ", re.sub(r"<script\b.*?</script>|<style\b.*?</style>", " ", page_html, flags=re.S))
    assert not re.search(r"\b[a-z]+_[a-z_]+\b", visible)

    # Bare v0.1-style alias string resolves as DISEASE_MATCH_ALIAS, never DISEASE_MATCH
    assert _resolve_context_disease_state(SYNTH_ALIAS, reg) == (SYNTH_DISEASE, DISEASE_MATCH_ALIAS, SYNTH_ALIAS)


def test_mixed_exact_and_resolved_label_counts_and_labels(
    reg: Registry, views: Path, tmp_path: Path
) -> None:
    papers_root = tmp_path / "papers"
    ko = {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_MOUSE_B, "label": "Synth_b"}}
    contexts = [
        _ctx(
            "exact_ctx",
            {"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME},
            taxon=MOUSE,
            anatomy=[{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}],
        ),
        _ctx(
            "alias_ctx",
            {"kind": "disease", "label": SYNTH_ALIAS},
            taxon=MOUSE,
            anatomy=[{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}],
        ),
    ]
    experiments = [
        {
            "experiment_id": f"e_{cid}",
            "locator": "Results",
            "assay": RNA_SEQ,
            "design": "controlled_laboratory_experiment",
            "context_id": cid,
            "variable": {**ko, "delivery": {"mode": "in_culture"}},
            "reported_n": 6,
            "reported_unit": "animal",
            "data_availability": {"kind": "not_deposited"},
        }
        for cid in ("exact_ctx", "alias_ctx")
    ]
    claims = [
        _bio_claim(
            "c01",
            ko,
            "increases",
            {"kind": "measured_outcome", "label": "shared pathway score"},
            "increase",
            "exact_ctx",
            asserted_strength="causal",
            comparison={"type": "two_group", "comparator": {"label": "wild-type littermates"}},
        ),
        _bio_claim(
            "c02",
            ko,
            "increases",
            {"kind": "measured_outcome", "label": "shared pathway score"},
            "increase",
            "alias_ctx",
            asserted_strength="causal",
            comparison={"type": "two_group", "comparator": {"label": "wild-type littermates"}},
        ),
    ]
    _write_v04_entry(papers_root, "PMC9927415", contexts=contexts, experiments=experiments, claims=claims)
    export_dir = tmp_path / "export"
    export_site_data([SYNTH_DISEASE], papers_root, views, export_dir, include_share_alike=False, reg=reg)
    d_doc = json.loads((export_dir / f"{SYNTH_DISEASE_RAW}.json").read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    assert list(jsonschema.Draft202012Validator(schema).iter_errors(d_doc)) == []

    # Mixed rows include an exact_id claim so the gene & tissue are counted once, while preserving mixed grade
    assert d_doc["stats"]["claims_from_papers"] == 1
    assert d_doc["coverage"]["genes_with_claims"] == 1
    assert d_doc["stats"]["tissues_and_cell_types"] == 1
    assert d_doc["tissues"]["tissue"]["affected"][0]["disease_match"] == "mixed"
    assert d_doc["tissues"]["tissue"]["affected"][0]["disease_match_label"] == "exact MONDO ID and resolved canonical disease alias"
    assert [r.get("disease_match") for r in d_doc["regulation"]] == [None, "resolved_label"]
    assert d_doc["regulation"][1]["disease_match_label"] == "resolved canonical disease alias"
    gene_links = {lc["claim_id"]: lc for g in d_doc["genes"] for lc in g["linked_claims"]}
    assert "disease_match" not in gene_links["PMC9927415.c01"]
    assert gene_links["PMC9927415.c02"]["disease_match"] == "resolved_label"
    page_html = render_disease_page(d_doc)
    assert "exact ID and resolved alias" in page_html
    assert "resolved alias" in page_html


def test_disease_context_html_escaping_and_map_overflow_cap(
    reg: Registry, views: Path, tmp_path: Path
) -> None:
    papers_root = tmp_path / "papers"
    xss_payload = "<img src=x onerror=alert(1)>"
    contexts = [_ctx("ds_ctx", {"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME})]
    claims = [
        _bio_claim(
            "c01",
            {"kind": "measured_outcome", "label": "serum marker Z"},
            "differs_between",
            {"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME},
            "increase",
            "ds_ctx",
            comparison={"type": "two_group", "comparator": {"label": "healthy donors"}},
        )
    ]
    _write_v04_entry(papers_root, "PMC9927414", contexts=contexts, claims=claims)

    export_dir = tmp_path / "export"
    export_site_data([SYNTH_DISEASE], papers_root, views, export_dir, include_share_alike=False, reg=reg)
    d_doc = json.loads((export_dir / f"{SYNTH_DISEASE_RAW}.json").read_text(encoding="utf-8"))
    d_doc["disease_context_claims"][0]["matched_label"] = xss_payload
    page_html = render_disease_page(d_doc)
    assert xss_payload not in page_html
    assert "&lt;img src=x onerror=alert(1)&gt;" in page_html

    # Map section escapes both sentence and matched_label
    map_xss = web_build._render_disease_context_section([
        {
            "disease_id": SYNTH_DISEASE,
            "disease_name": SYNTH_DISEASE_NAME,
            "claim_id": "PMC9927414.c01",
            "sentence": xss_payload,
            "grade_label": "disease context (context.disease_state)",
            "disease_match_label": "resolved canonical disease alias",
            "matched_label": "<script>alert(2)</script>",
        }
    ])
    assert xss_payload not in map_xss
    assert "&lt;img src=x onerror=alert(1)&gt;" in map_xss
    assert "<script>alert(2)</script>" not in map_xss
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in map_xss

    # Map section enforces MAP_OBSERVED_EDGE_CAP and shows overflow notice
    total = web_build.MAP_OBSERVED_EDGE_CAP + 5
    many_rows = [
        {
            "disease_id": SYNTH_DISEASE,
            "disease_name": SYNTH_DISEASE_NAME,
            "claim_id": f"PMC9927414.c{i:03d}",
            "sentence": f"Synthetic claim {i}.",
            "grade_label": "disease context (context.disease_state)",
            "disease_match_label": "exact MONDO ID",
            "matched_label": None,
        }
        for i in range(total)
    ]
    capped_html = web_build._render_disease_context_section(many_rows)
    assert capped_html.count('<td class="code-id">') == web_build.MAP_OBSERVED_EDGE_CAP
    assert f"Showing {web_build.MAP_OBSERVED_EDGE_CAP} of {total} disease-context claims" in capped_html

