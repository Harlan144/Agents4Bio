"""Tests for SRA/ENA/BioProject/GEO dataset mirror normalization and crosswalk safety."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from a4b.claim_identity import claim_pair_independence, evaluate_group_independence
from a4b.dataset_aliases import (
    ALIAS_TSV_HEADER,
    canonical_dataset_key,
    canonicalize_dataset_ids,
    load_dataset_aliases,
    normalize_dataset_accession,
)
from a4b.registry import Registry
from a4b.site import claims_map
import refresh_dataset_aliases as rda


def _make_claim_row(
    paper_id: str,
    claim_id: str,
    dataset_ids: list[str] | None,
    *,
    named_dataset_ids: list[str] | None = None,
    entry_dataset_ids: list[str] | None = None,
    direction: str = "increase",
) -> dict:
    subj = {"kind": "gene", "id": "ENSG00000197386", "label": "HTT"}
    obj = {"kind": "disease", "id": "MONDO:0007739", "label": "Huntington disease"}
    claim_key = json.dumps(["associated_with", None, "{}", None, None])
    named = list(dataset_ids) if (named_dataset_ids is None and dataset_ids is not None) else list(named_dataset_ids or [])
    entry = list(entry_dataset_ids) if entry_dataset_ids is not None else list(named)
    return {
        "paper_id": paper_id,
        "claim_id": claim_id,
        "claim_type": "quantitative_result",
        "claim_key": claim_key,
        "subject_json": json.dumps(subj),
        "object_json": json.dumps(obj),
        "predicate": "associated_with",
        "direction": direction,
        "significance": None,
        "dataset_ids": None if dataset_ids is None else json.dumps(dataset_ids),
        "named_dataset_ids": json.dumps(named),
        "entry_dataset_ids": json.dumps(entry),
        "verification_status": "unverified",
    }


def test_normalize_dataset_accession_prefixes_case_and_e_geod() -> None:
    assert normalize_dataset_accession("  GEO: gse64810  ") == "GSE64810"
    assert normalize_dataset_accession("SRA:srp051844") == "SRP051844"
    assert normalize_dataset_accession("ENA: prjna271929") == "PRJNA271929"
    assert normalize_dataset_accession("BioProject:PRJEB12345") == "PRJEB12345"
    assert normalize_dataset_accession("ArrayExpress: e-geod-64810") == "GSE64810"
    assert normalize_dataset_accession("E-GEOD-64810") == "GSE64810"
    assert normalize_dataset_accession("e-mtab-2206") == "E-MTAB-2206"
    assert normalize_dataset_accession("PHS000123.V1.P1") == "phs000123.v1.p1"
    assert normalize_dataset_accession("   ") == ""
    with pytest.raises(TypeError):
        normalize_dataset_accession(123)  # type: ignore[arg-type]


def test_e_geod_collides_with_gse_deterministically() -> None:
    ind = claim_pair_independence(
        "P1",
        ["E-GEOD-64810"],
        ["E-GEOD-64810"],
        ["E-GEOD-64810"],
        "P2",
        ["GSE64810"],
        ["GSE64810"],
        ["GSE64810"],
        alias_map={},
    )
    assert ind["independent"] is False
    assert ind["reason"] == "same_dataset"
    assert ind["shared_datasets"] == ["gse64810"]


def test_crosswalk_mirror_collision_and_non_matching_stay_independent() -> None:
    aliases = {
        "SRP051844": "GSE64810",
        "PRJNA271929": "GSE64810",
        "SRP072463": "GSE79666",
        "PRJNA316625": "GSE79666",
    }
    for a, b, expected in (
        ("SRP051844", "GSE64810", "gse64810"),
        ("PRJNA271929", "GSE64810", "gse64810"),
        ("SRP051844", "PRJNA271929", "gse64810"),
        ("SRP072463", "GSE79666", "gse79666"),
        ("PRJNA316625", "SRP072463", "gse79666"),
    ):
        ind = claim_pair_independence(
            "P1", [a], [a], [a], "P2", [b], [b], [b], alias_map=aliases
        )
        assert ind["independent"] is False
        assert ind["reason"] == "same_dataset"
        assert ind["shared_datasets"] == [expected]

    ind_diff = claim_pair_independence(
        "P1",
        ["GSE64810"],
        ["GSE64810"],
        ["GSE64810"],
        "P2",
        ["E-MTAB-2206"],
        ["E-MTAB-2206"],
        ["E-MTAB-2206"],
        alias_map=aliases,
    )
    assert ind_diff["independent"] is True
    assert ind_diff["rule"] == "different_datasets"
    assert ind_diff["shared_datasets"] == []

    # Distinct HD studies must NOT collide.
    ind_distinct_hd = claim_pair_independence(
        "P1",
        ["GSE64810"],
        ["GSE64810"],
        ["GSE64810"],
        "P2",
        ["SRP072463"],
        ["SRP072463"],
        ["SRP072463"],
        alias_map=aliases,
    )
    assert ind_distinct_hd["independent"] is True
    assert ind_distinct_hd["rule"] == "different_datasets"


def test_transitive_resolution_cycle_guard_and_max_depth() -> None:
    aliases = {
        "SRR100": "SRP200",
        "SRP200": "GSE300",
        "A1": "B1",
        "B1": "A1",
        "SELF1": "SELF1",
        "C0": "C1",
        "C1": "C2",
        "C2": "C1",
    }
    assert canonical_dataset_key("SRR100", aliases) == "gse300"
    assert canonical_dataset_key("srp200", aliases) == "gse300"
    assert canonicalize_dataset_ids(["SRR100", "SRA:SRP200", "E-GEOD-300"], aliases) == {"gse300"}

    # Cycles resolve all members to one deterministic representative.
    assert canonical_dataset_key("A1", aliases) == canonical_dataset_key("B1", aliases)
    assert canonical_dataset_key("C0", aliases) == canonical_dataset_key("C1", aliases)
    assert canonical_dataset_key("C1", aliases) == canonical_dataset_key("C2", aliases)
    assert canonical_dataset_key("SELF1", aliases) == "self1"

    # Depth cap prevents runaway traversal.
    deep = {f"D{i}": f"D{i + 1}" for i in range(15)}
    assert canonical_dataset_key("D0", deep) == "d8"


def test_load_dataset_aliases_missing_symlink_malformed_and_cache_refresh(tmp_path: Path) -> None:
    # Missing file returns {}.
    assert load_dataset_aliases(tmp_path) == {}

    reg_dir = tmp_path / "registry"
    reg_dir.mkdir()
    tsv_path = reg_dir / "dataset_aliases.tsv"
    tsv_path.write_text(
        "\t".join(ALIAS_TSV_HEADER) + "\nSRP051844\tGSE64810\tncbi_gds_ena\tstudy_geo_mirror\n",
        encoding="utf-8",
    )
    loaded = load_dataset_aliases(tmp_path)
    assert loaded == {"SRP051844": "GSE64810"}

    # Changing file size/content refreshes cached result.
    tsv_path.write_text(
        "\t".join(ALIAS_TSV_HEADER)
        + "\nSRP051844\tGSE64810\tncbi_gds_ena\tstudy_geo_mirror\n"
        + "PRJNA271929\tGSE64810\tncbi_gds_ena\tbioproject_geo_mirror\n",
        encoding="utf-8",
    )
    reloaded = load_dataset_aliases(tmp_path)
    assert reloaded == {"SRP051844": "GSE64810", "PRJNA271929": "GSE64810"}

    # Bad header, wrong column count, duplicate alias, self-map all raise.
    for bad in (
        "wrong\theader\n",
        "\t".join(ALIAS_TSV_HEADER) + "\nONLY_THREE\tCOLS\tHERE\n",
        "\t".join(ALIAS_TSV_HEADER) + "\nSRP1\tGSE1\ts\tr\nsrp1\tGSE2\ts\tr\n",
        "\t".join(ALIAS_TSV_HEADER) + "\nGSE1\tGSE1\ts\tr\n",
    ):
        tsv_path.write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError):
            load_dataset_aliases(tmp_path)

    # Symlink (and dangling symlink) raises.
    target = tmp_path / "outside.tsv"
    target.write_text("\t".join(ALIAS_TSV_HEADER) + "\n", encoding="utf-8")
    tsv_path.unlink()
    tsv_path.symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        load_dataset_aliases(tmp_path)

    target.unlink()
    with pytest.raises(ValueError, match="symlink"):
        load_dataset_aliases(tmp_path)


def test_raw_dataset_ids_preserved_verbatim() -> None:
    aliases = {"SRP051844": "GSE64810"}
    ds_a = ["SRP051844"]
    named_a = ["SRP051844"]
    entry_a = ["SRP051844"]
    ds_b = ["GSE64810"]
    named_b = ["GSE64810"]
    entry_b = ["GSE64810"]

    ind = claim_pair_independence(
        "P1", ds_a, named_a, entry_a, "P2", ds_b, named_b, entry_b, alias_map=aliases
    )
    assert ind["independent"] is False
    assert ds_a == ["SRP051844"]
    assert named_a == ["SRP051844"]
    assert entry_a == ["SRP051844"]

    ev = evaluate_group_independence(
        [
            _make_claim_row("P1", "P1.c1", ["SRP051844"]),
            _make_claim_row("P2", "P2.c1", ["GSE64810"]),
        ],
        alias_map=aliases,
    )
    assert ev["has_independent_pair"] is False
    assert ev["n_independent_papers"] == 1


def test_refresh_dataset_aliases_skips_ambiguous_umbrella_bioproject() -> None:
    rows, stats = rda.build_strict_aliases(
        bp_to_gses={
            "PRJNA999999": {"GSE111", "GSE222"},
            "PRJNA271929": {"GSE64810"},
        },
        gse_to_bps={
            "GSE111": {"PRJNA999999"},
            "GSE222": {"PRJNA999999"},
            "GSE64810": {"PRJNA271929"},
        },
        sec_to_gses={
            "SRP051844": {"GSE64810"},
            "SRP111": {"GSE111"},
        },
        gse_to_secs={
            "GSE64810": {"SRP051844"},
            "GSE111": {"SRP111"},
        },
        bp_to_sec={"PRJNA271929": {"SRP051844"}, "PRJNA999999": {"SRP111", "SRP222"}},
        sec_to_bp={"SRP051844": {"PRJNA271929"}, "SRP111": {"PRJNA999999"}},
        gsm_to_gses={"GSM1": {"GSE64810"}, "GSM2": {"GSE64810", "GSE99999"}},
        gds_to_gses={"GDS1": {"GSE64810"}},
        run_to_sec={"SRR1": {"SRP051844"}, "SRR_AMB": set()},
        run_to_bp={"SRR1": {"PRJNA271929"}, "SRR_AMB": {"PRJNA999999"}},
        exp_to_sec={"SRX1": {"SRP051844"}},
        exp_to_bp={"SRX1": {"PRJNA271929"}},
    )
    alias_map = {r[0]: r[1] for r in rows}
    assert alias_map["PRJNA271929"] == "GSE64810"
    assert alias_map["SRP051844"] == "GSE64810"
    assert alias_map["SRP111"] == "GSE111"
    assert alias_map["GSM1"] == "GSE64810"
    assert alias_map["GDS1"] == "GSE64810"
    assert alias_map["SRR1"] == "SRP051844"
    assert alias_map["SRX1"] == "SRP051844"

    # Umbrella BioProject, multi-series GSM, and run under umbrella BioProject must be skipped.
    assert "PRJNA999999" not in alias_map
    assert "GSM2" not in alias_map
    assert "SRR_AMB" not in alias_map
    assert stats["ambiguous_bioproject_to_gse_skipped"] == 1
    assert stats["ambiguous_gsm_to_gse_skipped"] == 1
    assert stats["ambiguous_run_skipped"] == 1


def test_site_claims_map_blocks_mirrored_pair_and_preserves_raw_ids(synth_reg: Registry) -> None:
    aliases = {"SRP051844": "GSE64810", "PRJNA271929": "GSE64810"}

    # Mirrored pair (SRP051844 vs GSE64810) stays a claim, not an edge.
    cm_mirror = claims_map(
        [
            _make_claim_row("P1", "P1.c1", ["SRP051844"]),
            _make_claim_row("P2", "P2.c1", ["GSE64810"]),
        ],
        {"P1": 2016, "P2": 2015},
        [],
        synth_reg,
        dataset_alias_map=aliases,
    )
    assert cm_mirror["counts"]["links"] == 1
    assert cm_mirror["counts"]["edge"] == 0
    assert cm_mirror["counts"]["two_paper_edges"] == 0
    link = cm_mirror["links"][0]
    assert link["status"] == "claim"
    exported_ds = {p["paper_id"]: p["dataset_ids"] for p in link["papers"]}
    assert exported_ds == {"P1": ["SRP051844"], "P2": ["GSE64810"]}

    # Deterministic E-GEOD-64810 vs GSE64810 also stays a claim even with empty crosswalk.
    cm_egeod = claims_map(
        [
            _make_claim_row("P1", "P1.c1", ["E-GEOD-64810"]),
            _make_claim_row("P2", "P2.c1", ["GSE64810"]),
        ],
        {"P1": 2016, "P2": 2015},
        [],
        synth_reg,
        dataset_alias_map={},
    )
    assert cm_egeod["counts"]["edge"] == 0
    assert cm_egeod["counts"]["two_paper_edges"] == 0

    # Unrelated datasets (GSE64810 vs E-MTAB-2206) still promote to an edge.
    cm_indep = claims_map(
        [
            _make_claim_row("P1", "P1.c1", ["GSE64810"]),
            _make_claim_row("P2", "P2.c1", ["E-MTAB-2206"]),
        ],
        {"P1": 2015, "P2": 2016},
        [],
        synth_reg,
        dataset_alias_map=aliases,
    )
    assert cm_indep["counts"]["edge"] == 1
    assert cm_indep["counts"]["two_paper_edges"] == 1
    assert cm_indep["links"][0]["status"] == "edge"
    assert cm_indep["links"][0]["independence_rule"] == "different_datasets"
