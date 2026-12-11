"""KAN-236: canonical catalogue IDs for age, ageing, lifespan, and senescence, plus optional unit on phenotype."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import cli, feeds, site  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import id_pattern, validate_entry_docs  # noqa: E402
from a4b.server.node_ids import is_full_node_id, is_valid_node_id  # noqa: E402

OBSOLETE_GO_IDS = ("GO:0007568", "GO:0007569", "GO:0010149")


@pytest.fixture(scope="module")
def reg() -> Registry:
    return Registry.load(REPO_ROOT)


def _make_entry(
    paper_id: str,
    claims: list[dict],
    *,
    taxon: str = "NCBITaxon:9606",
    design: str = "cross_sectional",
) -> dict:
    return {
        "paper": {
            "schema_version": "0.4",
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "paper_id": paper_id,
            "kind": "research",
            "title": f"Fixture study {paper_id} for age and ageing claims",
            "year": 2025,
            "access_status": "open_access_reuse",
        },
        "experiments": {
            "schema_version": "0.4",
            "paper_id": paper_id,
            "models": [],
            "contexts": [
                {
                    "context_id": f"{paper_id}.ctx1",
                    "taxon": taxon,
                    "anatomy": [],
                    "cell_type": [],
                    "model_system": "human_in_vivo" if taxon == "NCBITaxon:9606" else "animal_in_vivo",
                    "sex": "mixed",
                    "age_or_stage": "adult",
                }
            ],
            "experiments": [
                {
                    "experiment_id": f"{paper_id}.e1",
                    "locator": "Figure 1",
                    "assay": "OBI:0000699",
                    "design": design,
                    "context_id": f"{paper_id}.ctx1",
                    "reported_n": 20,
                    "reported_unit": "donor" if taxon == "NCBITaxon:9606" else "animal",
                    "data_availability": {"kind": "not_deposited", "accession_or_file": None},
                }
            ],
        },
        "claims": {
            "schema_version": "0.4",
            "paper_id": paper_id,
            "claims": claims,
        },
    }


def _claim(
    paper_id: str,
    cid: str,
    subject: dict,
    predicate: str,
    obj: dict,
    direction: str,
    *,
    claim_type: str = "quantitative_result",
    asserted_strength: str = "associational",
    significance: str | None = "significant",
    comparison: dict | None = None,
) -> dict:
    doc: dict = {
        "claim_id": cid,
        "context_id": f"{paper_id}.ctx1",
        "claim_type": claim_type,
        "subject": subject,
        "predicate": predicate,
        "object": obj,
        "direction": direction,
        "asserted_strength": asserted_strength,
        "author_certainty": "demonstrated",
        "backed_by": [f"{paper_id}.e1"],
        "rests_on": "text",
        "locator": {
            "section": "Results",
            "quote": f"Fixture sentence for {paper_id} {cid}.",
        },
    }
    if significance is not None:
        doc["significance"] = significance
    if comparison is not None:
        doc["comparison"] = comparison
    return doc


def test_seed_terms_and_registry_expose_canonical_age_ageing_senescence_terms(reg: Registry) -> None:
    seed_doc = yaml.safe_load((REPO_ROOT / "registry" / "seed_terms.yaml").read_text(encoding="utf-8"))
    by_id = {t["id"]: t for t in seed_doc["terms"]}

    for bad_go in OBSOLETE_GO_IDS:
        assert bad_go not in by_id
        assert reg.get(bad_go) is None

    expected = {
        "EFO:0000246": ("phenotype", "age"),
        "EFO:0022597": ("phenotype", "aging"),
        "OBA:VT0005372": ("phenotype", "life span determination trait"),
        "GO:0090398": ("pathway_or_process", "cellular senescence"),
        "GO:0090399": ("pathway_or_process", "replicative senescence"),
        "GO:0008340": ("pathway_or_process", "determination of adult lifespan"),
    }
    for tid, (kind, name) in expected.items():
        assert tid in by_id
        assert by_id[tid]["type"] == kind
        assert by_id[tid]["name"] == name
        got = reg.get(tid)
        assert got is not None
        assert got["type"] == kind
        assert got["name"] == name

    assert "ageing" in reg.get("EFO:0022597")["synonyms"]
    assert "pathway_or_process" in reg.term_types()
    assert {
        "subject": "OBA:VT0005372",
        "predicate": "phenotype_equivalent",
        "object": "MP:0010768",
        "source": "uPheno",
    } in seed_doc["relations"]


def test_cli_lookup_returns_canonical_age_terms_without_phenotype_warnings(
    reg: Registry, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(cli.Registry, "load", classmethod(lambda cls, **kw: reg))
    for query, kind_arg, expected_id in (
        ("age", "phenotype", "EFO:0000246"),
        ("ageing", None, "EFO:0022597"),
        ("replicative senescence", None, "GO:0090399"),
        ("cellular senescence", None, "GO:0090398"),
        ("determination of adult lifespan", None, "GO:0008340"),
        ("life span determination trait", None, "OBA:VT0005372"),
    ):
        argv = ["lookup", query, "--compact", "--limit", "5"]
        if kind_arg is not None:
            argv += ["--kind", kind_arg]
        rc = cli.main(argv)
        captured = capsys.readouterr()
        assert rc == 0
        assert expected_id in captured.out, f"{expected_id} missing from compact lookup for {query!r}: {captured.out}"

    for query, expected_id in (
        ("age", "EFO:0000246"),
        ("ageing", "EFO:0022597"),
        ("life span determination trait", "OBA:VT0005372"),
        ("extended life span", "WBPhenotype:0000061"),
    ):
        rc = cli.main(["lookup", query, "--kind", "phenotype", "--limit", "5"])
        captured = capsys.readouterr()
        assert rc == 0
        hits = json.loads(captured.out)
        match = next((h for h in hits if h["id"] == expected_id), None)
        assert match is not None
        assert cli.NOT_A_0_2_PHENOTYPE_ID not in match


def test_schema_id_patterns_for_phenotype_and_pathway_or_process() -> None:
    pheno_pat = id_pattern("phenotype")
    for valid_pheno in (
        "MP:0010768",
        "EFO:0000246",
        "EFO:0022597",
        "OBA:VT0005372",
        "OBA:0003653",
        "WBPhenotype:0000061",
    ):
        assert re.fullmatch(pheno_pat, valid_pheno), valid_pheno
    for bad_pheno in ("GO:0090399", "MONDO:0007027", "EFO:bad", "OBA:bad", "WBPhenotype:bad"):
        assert not re.fullmatch(pheno_pat, bad_pheno), bad_pheno

    go_pat = id_pattern("pathway_or_process")
    for valid_go in ("GO:0090398", "GO:0090399", "GO:0008340"):
        assert re.fullmatch(go_pat, valid_go), valid_go
    for bad_go in ("EFO:0000246", "MP:0010768", "GO:123", "GO:bad"):
        assert not re.fullmatch(go_pat, bad_go), bad_go


@pytest.mark.parametrize("unit", [None, "years", "months", "weeks", "days", "hours"])
def test_phenotype_efo_age_accepts_optional_unit_and_rejects_measures(reg: Registry, unit: str | None) -> None:
    age_ent: dict = {"kind": "phenotype", "id": "EFO:0000246", "label": "age"}
    if unit is not None:
        age_ent["unit"] = unit
    comp = {
        "type": "continuous",
        "adjusted_for": [{"kind": "phenotype", "id": "EFO:0000246", "label": "age", **({"unit": unit} if unit else {})}],
    }
    entry = _make_entry(
        "PMC9990001",
        [
            _claim(
                "PMC9990001",
                "PMC9990001.c01",
                age_ent,
                "positively_associated_with",
                {"kind": "measured_outcome", "label": "antibody titer", "unit": "IU/mL"},
                "increase",
                comparison=comp,
            )
        ],
    )
    assert validate_entry_docs(entry, reg=reg) == []


def test_measures_and_unit_restrictions_enforced(reg: Registry) -> None:
    # Negative control: phenotype cannot carry `measures`
    bad_pheno_measures = _make_entry(
        "PMC9990002",
        [
            _claim(
                "PMC9990002",
                "PMC9990002.c01",
                {
                    "kind": "phenotype",
                    "id": "EFO:0000246",
                    "label": "age",
                    "measures": {"kind": "organism", "id": "NCBITaxon:9606", "label": "human"},
                },
                "positively_associated_with",
                {"kind": "measured_outcome", "label": "marker level"},
                "increase",
                comparison={"type": "continuous"},
            )
        ],
    )
    errs = validate_entry_docs(bad_pheno_measures, reg=reg)
    assert errs and any("only a measured outcome has measures" in e for e in errs), errs

    # Negative control: other / pathway_or_process / gene cannot carry `unit`
    for bad_ent in (
        {"kind": "other", "label": "score", "description": "composite score", "unit": "points"},
        {"kind": "pathway_or_process", "id": "GO:0090398", "label": "cellular senescence", "unit": "%"},
        {"kind": "gene", "id": "ENSG00000128272", "label": "ATF4", "unit": "TPM"},
    ):
        bad_unit = _make_entry(
            "PMC9990003",
            [
                _claim(
                    "PMC9990003",
                    "PMC9990003.c01",
                    bad_ent,
                    "positively_associated_with",
                    {"kind": "measured_outcome", "label": "outcome"},
                    "increase",
                    comparison={"type": "continuous"},
                )
            ],
        )
        errs = validate_entry_docs(bad_unit, reg=reg)
        assert errs and any("only a measured outcome or phenotype has unit" in e for e in errs), (bad_ent, errs)

    # Positive control: measured_outcome keeps both `measures` and `unit`
    good_mo = _make_entry(
        "PMC9990004",
        [
            _claim(
                "PMC9990004",
                "PMC9990004.c01",
                {"kind": "phenotype", "id": "EFO:0000246", "label": "age", "unit": "years"},
                "positively_associated_with",
                {
                    "kind": "measured_outcome",
                    "label": "IC50",
                    "measures": {"kind": "chemical", "id": "CHEBI:9168", "label": "sirolimus"},
                    "unit": "nM",
                },
                "increase",
                comparison={"type": "continuous"},
            )
        ],
    )
    assert validate_entry_docs(good_mo, reg=reg) == []


def test_pathway_or_process_accepts_active_go_and_refuses_obsolete_go(reg: Registry) -> None:
    # Active GO IDs and unresolved pathway_or_process validate cleanly
    valid = _make_entry(
        "PMC9990005",
        [
            _claim(
                "PMC9990005",
                "PMC9990005.c01",
                {"kind": "gene_set", "label": "upregulated genes", "defined_as": "genes upregulated in old vs young"},
                "enriched_in",
                {"kind": "pathway_or_process", "id": "GO:0090399", "label": "replicative senescence"},
                "present",
                comparison={"type": "two_group", "comparator": {"label": "all genes"}},
            ),
            _claim(
                "PMC9990005",
                "PMC9990005.c02",
                {"kind": "gene_set", "label": "upregulated genes", "defined_as": "genes upregulated in old vs young"},
                "enriched_in",
                {"kind": "pathway_or_process", "label": "apoptosis"},
                "present",
                comparison={"type": "two_group", "comparator": {"label": "all genes"}},
            ),
            _claim(
                "PMC9990005",
                "PMC9990005.c03",
                {"kind": "phenotype", "id": "EFO:0022597", "label": "ageing"},
                "positively_associated_with",
                {"kind": "pathway_or_process", "id": "GO:0090398", "label": "cellular senescence"},
                "increase",
                claim_type="open_question",
                significance=None,
                direction="not_stated",
            ) if False else _claim(
                "PMC9990005",
                "PMC9990005.c03",
                {"kind": "phenotype", "id": "EFO:0022597", "label": "ageing"},
                "associated_with",
                {"kind": "pathway_or_process", "id": "GO:0090398", "label": "cellular senescence"},
                "not_stated",
                claim_type="open_question",
                significance=None,
            ),
        ],
    )
    assert validate_entry_docs(valid, reg=reg) == []

    # Obsolete GO IDs must be rejected both by JSON schema (skip_registry=True) and with registry
    for bad_go in OBSOLETE_GO_IDS:
        bad_entry = _make_entry(
            "PMC9990006",
            [
                _claim(
                    "PMC9990006",
                    "PMC9990006.c01",
                    {"kind": "gene_set", "label": "upregulated genes", "defined_as": "genes upregulated"},
                    "enriched_in",
                    {"kind": "pathway_or_process", "id": bad_go, "label": "aging"},
                    "present",
                    comparison={"type": "two_group", "comparator": {"label": "all genes"}},
                )
            ],
        )
        assert validate_entry_docs(bad_entry, skip_registry=True), f"{bad_go} should fail schema"
        assert validate_entry_docs(bad_entry, reg=reg), f"{bad_go} should fail full validation"

        bad_pheno = _make_entry(
            "PMC9990007",
            [
                _claim(
                    "PMC9990007",
                    "PMC9990007.c01",
                    {"kind": "phenotype", "id": bad_go, "label": "aging"},
                    "positively_associated_with",
                    {"kind": "measured_outcome", "label": "score"},
                    "increase",
                    comparison={"type": "continuous"},
                )
            ],
        )
        assert validate_entry_docs(bad_pheno, skip_registry=True), f"{bad_go} on phenotype should fail schema"

    # Unregistered valid-syntax GO ID is refused by registry check, wrong-type ID refused too
    unreg_go = _make_entry(
        "PMC9990008",
        [
            _claim(
                "PMC9990008",
                "PMC9990008.c01",
                {"kind": "gene_set", "label": "upregulated genes", "defined_as": "genes upregulated"},
                "enriched_in",
                {"kind": "pathway_or_process", "id": "GO:9999999", "label": "hypothetical process"},
                "present",
                comparison={"type": "two_group", "comparator": {"label": "all genes"}},
            )
        ],
    )
    errs = validate_entry_docs(unreg_go, reg=reg)
    assert errs == ["claims.yaml: $.claims[0].object.id: 'GO:9999999' is not in the registry"], errs


def test_site_strict_id_kinds_and_claims_map_unification(reg: Registry, tmp_path: Path) -> None:
    assert set(site.OPTIONAL_ID_KINDS) == {"pathway_or_process", "measured_outcome"}
    assert "pathway_or_process" not in site.STRICT_ID_KINDS
    assert "measured_outcome" not in site.STRICT_ID_KINDS
    assert "phenotype" in site.STRICT_ID_KINDS
    assert "gene" in site.STRICT_ID_KINDS

    papers_root = tmp_path / "papers"
    # Paper A: age in years, unresolved apoptosis, unresolved cell viability, discrete age bracket
    e1 = _make_entry(
        "PMC9990011",
        [
            _claim(
                "PMC9990011",
                "PMC9990011.c01",
                {"kind": "phenotype", "id": "EFO:0000246", "label": "age", "unit": "years"},
                "positively_associated_with",
                {"kind": "measured_outcome", "label": "Cell Viability"},
                "increase",
                comparison={"type": "continuous"},
            ),
            _claim(
                "PMC9990011",
                "PMC9990011.c02",
                {"kind": "gene_set", "label": "set A", "defined_as": "set A genes"},
                "enriched_in",
                {"kind": "pathway_or_process", "label": "Apoptosis"},
                "present",
                comparison={"type": "two_group", "comparator": {"label": "all genes"}},
            ),
            _claim(
                "PMC9990011",
                "PMC9990011.c03",
                {"kind": "gene_set", "label": "set B", "defined_as": "set B genes"},
                "enriched_in",
                {"kind": "pathway_or_process", "id": "GO:0090399", "label": "replicative senescence"},
                "present",
                comparison={"type": "two_group", "comparator": {"label": "all genes"}},
            ),
            _claim(
                "PMC9990011",
                "PMC9990011.c04",
                {"kind": "measured_outcome", "label": "gait speed"},
                "differs_between",
                {"kind": "other", "label": "41–50 age group", "description": "age bracket 41-50"},
                "increase",
                comparison={"type": "two_group", "comparator": {"label": "18–20 age group"}},
            ),
            _claim(
                "PMC9990011",
                "PMC9990011.c05",
                {"kind": "measured_outcome", "label": "gait speed"},
                "differs_between",
                {"kind": "other", "label": "21–30 age group", "description": "age bracket 21-30"},
                "increase",
                comparison={"type": "two_group", "comparator": {"label": "18–20 age group"}},
            ),
        ],
    )
    # Paper B: age in days (mouse), unresolved apoptosis, unresolved cell viability, OBA lifespan
    e2 = _make_entry(
        "PMC9990012",
        [
            _claim(
                "PMC9990012",
                "PMC9990012.c01",
                {"kind": "phenotype", "id": "EFO:0000246", "label": "age of the mouse", "unit": "days"},
                "positively_associated_with",
                {"kind": "measured_outcome", "label": "cell viability"},
                "increase",
                comparison={"type": "continuous"},
            ),
            _claim(
                "PMC9990012",
                "PMC9990012.c02",
                {"kind": "gene_set", "label": "set C", "defined_as": "set C genes"},
                "enriched_in",
                {"kind": "pathway_or_process", "label": "apoptosis"},
                "present",
                comparison={"type": "two_group", "comparator": {"label": "all genes"}},
            ),
            _claim(
                "PMC9990012",
                "PMC9990012.c03",
                {"kind": "phenotype", "id": "EFO:0022597", "label": "ageing"},
                "positively_associated_with",
                {"kind": "phenotype", "id": "OBA:VT0005372", "label": "lifespan"},
                "increase",
                comparison={"type": "continuous"},
            ),
        ],
        taxon="NCBITaxon:10090",
    )
    # Paper C: age in months (mouse)
    e3 = _make_entry(
        "PMC9990013",
        [
            _claim(
                "PMC9990013",
                "PMC9990013.c01",
                {"kind": "phenotype", "id": "EFO:0000246", "label": "age", "unit": "months"},
                "positively_associated_with",
                {"kind": "measured_outcome", "label": "cell viability"},
                "increase",
                comparison={"type": "continuous"},
            ),
        ],
        taxon="NCBITaxon:10090",
    )

    for pid, entry in (("PMC9990011", e1), ("PMC9990012", e2), ("PMC9990013", e3)):
        assert validate_entry_docs(entry, reg=reg) == []
        pdir = papers_root / pid[:7] / pid
        pdir.mkdir(parents=True)
        for fname in ("paper", "experiments", "claims"):
            (pdir / f"{fname}.yaml").write_text(yaml.safe_dump(entry[fname], sort_keys=False), encoding="utf-8")

    cmap = site.claims_map(*site.claims_map_input(papers_root, reg), reg)
    nodes = {n["id"]: n for n in cmap["nodes"]}

    # EFO:0000246 stays ONE unified node across years, days, and months
    assert "phenotype:EFO:0000246" in nodes
    assert nodes["phenotype:EFO:0000246"]["n_papers"] == 3
    assert nodes["phenotype:EFO:0000246"]["has_registry_id"] is True
    assert not any(nid.startswith("PMC") and "EFO:0000246" in nid for nid in nodes)

    # Unresolved pathway_or_process and measured_outcome stay global (not paper-scoped)
    assert "pathway_or_process:apoptosis" in nodes
    assert nodes["pathway_or_process:apoptosis"]["n_papers"] == 2
    assert "measured_outcome:cell viability" in nodes
    assert nodes["measured_outcome:cell viability"]["n_papers"] == 3
    assert not any(nid.startswith("PMC") and ("apoptosis" in nid or "cell viability" in nid) for nid in nodes)

    # Canonical GO and EFO aging / OBA lifespan nodes are global and identified
    assert nodes["pathway_or_process:GO:0090399"]["has_registry_id"] is True
    assert nodes["phenotype:EFO:0022597"]["has_registry_id"] is True
    assert nodes["phenotype:OBA:VT0005372"]["has_registry_id"] is True

    # Discrete age brackets stay paper-scoped `other` nodes and do not collide in link keys
    assert "PMC9990011:other:41–50 age group" in nodes
    assert "PMC9990011:other:21–30 age group" in nodes
    stratum_links = [
        lk for lk in cmap["links"]
        if lk["target"] in ("PMC9990011:other:41–50 age group", "PMC9990011:other:21–30 age group")
    ]
    assert len(stratum_links) == 2
    assert stratum_links[0]["key"] != stratum_links[1]["key"]


def test_node_ids_feeds_and_frontend_curies_accept_age_catalogue_ids() -> None:
    valid_curies = (
        "EFO:0000246",
        "EFO:0022597",
        "OBA:VT0005372",
        "OBA:0003653",
        "WBPhenotype:0000061",
        "GO:0090398",
        "GO:0090399",
        "GO:0008340",
    )
    for curie in valid_curies:
        assert is_valid_node_id(curie), curie
        assert feeds.validate_entity_curie(curie) == curie

    for full_id in (
        "phenotype:EFO:0000246",
        "phenotype:EFO:0022597",
        "phenotype:OBA:VT0005372",
        "phenotype:WBPhenotype:0000061",
        "pathway_or_process:GO:0090398",
        "pathway_or_process:GO:0090399",
        "pathway_or_process:GO:0008340",
    ):
        assert is_valid_node_id(full_id), full_id
        assert is_full_node_id(full_id), full_id

    for bad_curie in ("OBA:bad", "OBA:123", "OBA:VT123", "EFO:bad", "GO:123"):
        assert not is_valid_node_id(bad_curie), bad_curie
        with pytest.raises(feeds.InvalidFeedIdError):
            feeds.validate_entity_curie(bad_curie)

    # Reserved OBA prefix must also be rejected inside gene_set:<source>:<id> keys
    for bad_node in ("gene_set:OBA:bad", "gene_set:OBA:123", "perturbation:treatment gene_set:OBA:bad"):
        assert not is_valid_node_id(bad_node), bad_node

    js_text = (REPO_ROOT / "web" / "assets" / "map_network.js").read_text(encoding="utf-8")
    assert r"/^OBA:(?:[0-9]{7}|VT[0-9]{7})$/" in js_text


def test_schema_validator_rejects_unanchored_and_lowercase_ids() -> None:
    for bad_pheno in (
        "xMP:0010768",
        "bad_EFO:0000246",
        "EFO:0000246_bad",
        "WBPhenotype:0000061_bad",
        "efo:0000246",
        "mp:0010768",
        "oba:VT0005372",
    ):
        entry = _make_entry(
            "PMC9990021",
            [
                _claim(
                    "PMC9990021",
                    "PMC9990021.c01",
                    {"kind": "phenotype", "id": bad_pheno, "label": "age"},
                    "positively_associated_with",
                    {"kind": "measured_outcome", "label": "score"},
                    "increase",
                    comparison={"type": "continuous"},
                )
            ],
        )
        assert validate_entry_docs(entry, skip_registry=True), f"phenotype id {bad_pheno!r} should fail schema"

    for bad_go in ("xGO:0090398", "GO:0090398_bad", "GO:00903980", "go:0090398"):
        entry = _make_entry(
            "PMC9990022",
            [
                _claim(
                    "PMC9990022",
                    "PMC9990022.c01",
                    {"kind": "gene_set", "label": "set A", "defined_as": "set A genes"},
                    "enriched_in",
                    {"kind": "pathway_or_process", "id": bad_go, "label": "cellular senescence"},
                    "present",
                    comparison={"type": "two_group", "comparator": {"label": "all genes"}},
                )
            ],
        )
        assert validate_entry_docs(entry, skip_registry=True), f"pathway_or_process id {bad_go!r} should fail schema"


def test_registry_type_mismatches_rejected_for_phenotype_and_pathway(reg: Registry) -> None:
    # Assay EFO id must be rejected on kind: phenotype
    assay_as_pheno = _make_entry(
        "PMC9990023",
        [
            _claim(
                "PMC9990023",
                "PMC9990023.c01",
                {"kind": "phenotype", "id": "EFO:0008913", "label": "scRNA-seq"},
                "positively_associated_with",
                {"kind": "measured_outcome", "label": "score"},
                "increase",
                comparison={"type": "continuous"},
            )
        ],
    )
    errs = validate_entry_docs(assay_as_pheno, reg=reg)
    assert errs and "has registry type 'assay', expected phenotype for kind 'phenotype'" in errs[0], errs

    # GO id on phenotype and MP id on pathway_or_process must be rejected
    go_on_pheno = _make_entry(
        "PMC9990024",
        [
            _claim(
                "PMC9990024",
                "PMC9990024.c01",
                {"kind": "phenotype", "id": "GO:0090398", "label": "cellular senescence"},
                "positively_associated_with",
                {"kind": "measured_outcome", "label": "score"},
                "increase",
                comparison={"type": "continuous"},
            )
        ],
    )
    assert validate_entry_docs(go_on_pheno, reg=reg)

    mp_on_pathway = _make_entry(
        "PMC9990025",
        [
            _claim(
                "PMC9990025",
                "PMC9990025.c01",
                {"kind": "gene_set", "label": "set A", "defined_as": "set A genes"},
                "enriched_in",
                {"kind": "pathway_or_process", "id": "MP:0010768", "label": "mortality/aging"},
                "present",
                comparison={"type": "two_group", "comparator": {"label": "all genes"}},
            )
        ],
    )
    assert validate_entry_docs(mp_on_pathway, reg=reg)

    # Mock registry with wrong type on a GO id must be rejected for pathway_or_process
    class _StubReg:
        def exists(self, tid: str, expected_types: set[str] | None = None) -> bool:
            return tid == "OBI:0000699" and (expected_types is None or "assay" in expected_types)

        def get(self, tid: str) -> dict | None:
            if tid == "GO:0090398":
                return {"id": tid, "type": "assay", "name": "wrong type"}
            return None

    wrong_go_type = _make_entry(
        "PMC9990026",
        [
            _claim(
                "PMC9990026",
                "PMC9990026.c01",
                {"kind": "gene_set", "label": "set A", "defined_as": "set A genes"},
                "enriched_in",
                {"kind": "pathway_or_process", "id": "GO:0090398", "label": "cellular senescence"},
                "present",
                comparison={"type": "two_group", "comparator": {"label": "all genes"}},
            )
        ],
    )
    errs_stub = validate_entry_docs(wrong_go_type, reg=_StubReg())
    assert errs_stub and "has registry type 'assay', expected biological_process or pathway_or_process" in errs_stub[0], errs_stub


def test_site_unit_ignored_in_label_node_key_and_kept_in_measured_outcome_link_key(
    reg: Registry, tmp_path: Path
) -> None:
    papers_root = tmp_path / "papers"
    entries = [
        (
            "PMC9990031",
            _make_entry(
                "PMC9990031",
                [
                    _claim(
                        "PMC9990031",
                        "PMC9990031.c01",
                        {"kind": "gene", "id": "ENSG00000128272", "label": "ATF4"},
                        "positively_associated_with",
                        {"kind": "measured_outcome", "label": "antibody titer", "unit": "IU/mL"},
                        "increase",
                        comparison={"type": "continuous"},
                    )
                ],
            ),
        ),
        (
            "PMC9990032",
            _make_entry(
                "PMC9990032",
                [
                    _claim(
                        "PMC9990032",
                        "PMC9990032.c01",
                        {"kind": "gene", "id": "ENSG00000128272", "label": "ATF4"},
                        "positively_associated_with",
                        {"kind": "measured_outcome", "label": "antibody titer", "unit": "ng/mL"},
                        "increase",
                        comparison={"type": "continuous"},
                    )
                ],
            ),
        ),
        (
            "PMC9990033",
            _make_entry(
                "PMC9990033",
                [
                    _claim(
                        "PMC9990033",
                        "PMC9990033.c01",
                        {"kind": "gene", "id": "ENSG00000128272", "label": "ATF4"},
                        "positively_associated_with",
                        {"kind": "measured_outcome", "label": "antibody titer", "unit": "IU/mL"},
                        "increase",
                        comparison={"type": "continuous"},
                    )
                ],
            ),
        ),
    ]
    for pid, entry in entries:
        assert validate_entry_docs(entry, reg=reg) == []
        pdir = papers_root / pid[:7] / pid
        pdir.mkdir(parents=True)
        for fname in ("paper", "experiments", "claims"):
            (pdir / f"{fname}.yaml").write_text(yaml.safe_dump(entry[fname], sort_keys=False), encoding="utf-8")

    cmap = site.claims_map(*site.claims_map_input(papers_root, reg), reg)
    nodes = {n["id"]: n for n in cmap["nodes"]}
    # Label-keyed measured_outcome node ignores unit so all 3 papers share one node
    assert "measured_outcome:antibody titer" in nodes
    assert nodes["measured_outcome:antibody titer"]["n_papers"] == 3
    # Same-unit papers join into an edge while differing-unit measured_outcome links stay distinct
    assert len(cmap["links"]) == 2
    by_papers = sorted((lk["n_papers"], lk["status"]) for lk in cmap["links"])
    assert by_papers == [(1, "claim"), (2, "edge")]


def test_phenotype_unit_ignored_in_claims_map_link_keys_and_merges_across_units(
    reg: Registry, tmp_path: Path
) -> None:
    papers_root = tmp_path / "papers"
    for idx, unit in enumerate(("years", "months", None)):
        pid = f"PMC999004{idx}"
        subj: dict = {"kind": "phenotype", "id": "EFO:0000246", "label": "age"}
        if unit is not None:
            subj["unit"] = unit
        entry = _make_entry(
            pid,
            [
                _claim(
                    pid,
                    f"{pid}.c01",
                    subj,
                    "positively_associated_with",
                    {"kind": "measured_outcome", "label": "fixture antibody titer"},
                    "increase",
                    comparison={"type": "continuous"},
                )
            ],
        )
        assert validate_entry_docs(entry, reg=reg) == []
        pdir = papers_root / pid[:7] / pid
        pdir.mkdir(parents=True)
        for fname in ("paper", "experiments", "claims"):
            (pdir / f"{fname}.yaml").write_text(yaml.safe_dump(entry[fname], sort_keys=False), encoding="utf-8")

    cmap = site.claims_map(*site.claims_map_input(papers_root, reg), reg)
    age_links = [lk for lk in cmap["links"] if "phenotype:EFO:0000246" in (lk["source"], lk["target"])]
    assert len(age_links) == 1
    assert age_links[0]["status"] == "edge"
    assert age_links[0]["n_papers"] == 3
    assert age_links[0]["n_claims"] == 3


def test_build_registry_v1_seed_check_scopes_efo_phenotype_as_subset_not_loaded(
    monkeypatch, tmp_path: Path
) -> None:
    spec = importlib.util.spec_from_file_location("kan236_build_registry_v1", REPO_ROOT / "scripts" / "build_registry_v1.py")
    brv1 = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(brv1)

    cfg = {
        "species": [
            {
                "key": "human",
                "taxon": "NCBITaxon:9606",
                "scientific_name": "Homo sapiens",
                "ensembl_name": "homo_sapiens",
                "core": True,
                "assembly": "GRCh38",
                "release": "116",
                "provider": "ensembl",
                "gtf": "https://example.org/human.gtf.gz",
            },
            {
                "key": "mouse",
                "taxon": "NCBITaxon:10090",
                "scientific_name": "Mus musculus",
                "ensembl_name": "mus_musculus",
                "core": False,
                "assembly": "GRCm39",
                "release": "116",
                "provider": "ensembl",
                "gtf": "https://example.org/mouse.gtf.gz",
                "orthologs": {
                    "file": "registry_v1_orthologs.tsv.gz",
                    "urls": ["https://example.org/Compara.116.protein_default.homologies.tsv.gz"],
                },
            },
        ],
        "ortholog_reference": "human",
        "taxonomy": {"url": "https://example.org/taxdmp_2026-12-01.zip"},
    }
    sources_dir = tmp_path / "sources"
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    dl_log = {}
    for src in brv1.all_sources(cfg):
        p = brv1._path(sources_dir, src)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"stub")
        dl_log[src["key"]] = {"retrieved": "2026-12-01"}
    (sources_dir / "downloads.json").write_text(json.dumps(dl_log), encoding="utf-8")

    monkeypatch.setattr(brv1, "verify_source", lambda *a, **kw: None)
    monkeypatch.setattr(brv1, "load_species_genes", lambda *a, **kw: {})
    monkeypatch.setattr(brv1, "mark_ambiguous", lambda *a, **kw: {})
    monkeypatch.setattr(
        brv1,
        "parse_taxonomy",
        lambda *a, **kw: (
            [
                {"id": "NCBITaxon:9606", "type": "taxon", "name": "Homo sapiens", "rank": "species", "source": "test", "synonyms": []},
                {"id": "NCBITaxon:10090", "type": "taxon", "name": "Mus musculus", "rank": "species", "source": "test", "synonyms": []},
            ],
            {},
        ),
    )

    def _fake_parse_onto(_path, key, _excl):
        if key == "mp":
            return ([{"id": "MP:0010768", "type": "phenotype", "name": "mortality/aging", "synonyms": []}], {}, {"data_version": "test", "header_licence": []})
        if key == "efo":
            return ([{"id": "EFO:0008913", "type": "assay", "name": "single-cell RNA sequencing", "synonyms": []}], {}, {"data_version": "test", "header_licence": []})
        return ([], {}, {"data_version": "test", "header_licence": []})

    monkeypatch.setattr(brv1, "parse_ontology", _fake_parse_onto)
    monkeypatch.setattr(brv1, "parse_compara", lambda *a, **kw: {"mouse": []})

    brv1.build(sources_dir, cfg, out_dir)
    rows = {
        cols[0]: cols[3]
        for line in (out_dir / "registry_v1_seed_check.tsv").read_text(encoding="utf-8").splitlines()[1:]
        if (cols := line.split("\t"))
    }
    assert rows["EFO:0000246"] == "subset_not_loaded"
    assert rows["EFO:0022597"] == "subset_not_loaded"
    assert rows["OBA:VT0005372"] == "prefix_not_loaded"
    assert rows["GO:0090398"] == "prefix_not_loaded"
    assert rows["MP:0010768"] == "match"
    assert rows["EFO:0008913"] == "match"
