"""KAN-64: claim-versus-observed reproduction check in compiler and question view."""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_ROOT = REPO_ROOT / "examples"
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.compiler import (  # noqa: E402
    REPRO_APPROX_REL_TOL,
    REPRO_EXACT_REL_TOL,
    REPRO_SCALE_FLOOR,
    _link_reproduction,
    classify_claim_reproduction,
    compile_map,
    render_question_view,
)
from a4b.models import run_dataset_models  # noqa: E402

EXACT_LINK = dict(
    effect_metric="log2FC",
    model_status="estimable",
    measured=True,
    link_status="rubric_confirmed",
    link_type="same_experiment",
    modality_match="same",
    context_match="exact",
)


def test_reproduction_exact_and_approximate_boundaries() -> None:
    assert REPRO_EXACT_REL_TOL == 0.10
    assert REPRO_APPROX_REL_TOL == 0.50
    assert REPRO_SCALE_FLOOR == 1e-6

    r_exact = classify_claim_reproduction("decrease", None, {"log2_fold_change": -1.00}, -1.10, 0.10, **EXACT_LINK)
    assert r_exact["direction_agreement"] == "agrees"
    assert r_exact["reproduction_status"] == "reproduced_exact"

    r_over_exact = classify_claim_reproduction("decrease", None, {"log2_fold_change": -1.00}, -1.101, 0.10, **EXACT_LINK)
    assert r_over_exact["direction_agreement"] == "agrees"
    assert r_over_exact["reproduction_status"] == "approximate_reconstruction"

    r_approx_edge = classify_claim_reproduction("decrease", None, {"log2_fold_change": -1.00}, -1.50, 0.10, **EXACT_LINK)
    assert r_approx_edge["reproduction_status"] == "approximate_reconstruction"

    r_over_approx = classify_claim_reproduction("decrease", None, {"log2_fold_change": -1.00}, -1.501, 0.10, **EXACT_LINK)
    assert r_over_approx["reproduction_status"] == "not_reproduced"


def test_direction_signing_and_disagreement_rule() -> None:
    # B1: unsigned positive log2FC on a decrease claim (e.g. PMC6523994) signs negative to match data.
    r_unsigned = classify_claim_reproduction("decrease", None, {"log2_fold_change": 4.3}, -4.3, 0.20, **EXACT_LINK)
    assert r_unsigned["direction_agreement"] == "agrees"
    assert r_unsigned["reproduction_status"] == "reproduced_exact"
    assert r_unsigned["claimed_value"] == -4.3

    # B1: decrease claim with positive value when data go UP must be not_reproduced (never reproduced_exact).
    r_dec_up = classify_claim_reproduction("decrease", None, {"log2_fold_change": 1.35}, 1.35, 0.10, **EXACT_LINK)
    assert r_dec_up["direction_agreement"] == "disagrees"
    assert r_dec_up["reproduction_status"] == "not_reproduced"

    # B1: increase claim with negative value when data go DOWN must be not_reproduced.
    r_inc_down = classify_claim_reproduction("increase", None, {"log2_fold_change": -1.0}, -1.0, 0.10, **EXACT_LINK)
    assert r_inc_down["direction_agreement"] == "disagrees"
    assert r_inc_down["reproduction_status"] == "not_reproduced"

    # Wide 95% CI inclusion must NOT count as reproduced (-1.35 is inside -0.60 +/- 1.96*0.50 = [-1.58, 0.38]).
    r_wide_ci = classify_claim_reproduction("decrease", None, {"log2_fold_change": -1.35}, -0.60, 0.50, **EXACT_LINK)
    assert r_wide_ci["direction_agreement"] == "agrees"
    assert r_wide_ci["reproduction_status"] == "not_reproduced"

    # Observed zero when non-zero effect was claimed.
    r_obs_zero = classify_claim_reproduction("increase", None, {"log2_fold_change": 1.0}, 0.0, 0.10, **EXACT_LINK)
    assert r_obs_zero["direction_agreement"] == "null_vs_claimed"
    assert r_obs_zero["reproduction_status"] == "not_reproduced"

    # Null claim contradicted by significant observed effect (even tiny within scale floor).
    r_null_sig = classify_claim_reproduction(
        "null", None, {"log2_fold_change": 0.0}, 5e-8, 1e-8, observed_p_value=0.001,
        **{k: v for k, v in EXACT_LINK.items() if k != "link_status"}, link_status="proposed",
    )
    assert r_null_sig["direction_agreement"] == "disagrees"
    assert r_null_sig["reproduction_status"] == "not_reproduced"


def test_scale_floor_only_applies_to_exact_zero() -> None:
    # B3: non-zero tiny reported values use |claimed| as denominator, never the 1e-6 floor.
    for rep, obs, want in (
        (1e-9, 1e-7, "not_reproduced"),
        (5e-7, 6e-7, "approximate_reconstruction"),
        (5e-7, 9e-7, "not_reproduced"),
        (-2e-7, -2.5e-7, "approximate_reconstruction"),
        (1e-9, -1e-9, "not_reproduced"),
    ):
        d = "increase" if rep > 0 else "decrease"
        got = classify_claim_reproduction(d, None, {"log2_fold_change": rep}, obs, 1e-8, **EXACT_LINK)
        assert got["reproduction_status"] == want, (rep, obs, want, got)

    # Exact zero claimed uses max(|0.0|, 1e-6) = 1e-6 floor.
    for obs, want in ((0.0, "reproduced_exact"), (1e-7, "reproduced_exact"), (3e-7, "approximate_reconstruction"), (1e-5, "not_reproduced")):
        got = classify_claim_reproduction(
            "null", None, {"log2_fold_change": 0.0}, obs, 0.05, observed_p_value=0.99,
            **{k: v for k, v in EXACT_LINK.items() if k != "link_status"}, link_status="proposed",
        )
        assert got["reproduction_status"] == want, (obs, want, got)


def test_strict_scale_matching_and_t_test_specificity() -> None:
    # B2: bare magnitude (unscaled) and cross-scale keys MUST return not_computable.
    cross_scale_cases = [
        ("increase", 2.0, None, 2.0, "log2FC"),
        ("decrease", -1.35, None, -1.35, "SMD_or_diff"),
        ("increase", None, {"effect_size": 1.0}, 1.0, "log2FC"),
        ("increase", None, {"beta": 1.0}, 1.0, "log2FC"),
        ("decrease", None, {"mean_beta_difference": -0.135}, -0.135, "log2FC"),
        ("increase", None, {"log_fc": 1.0}, 1.0, "log2FC"),
        ("increase", None, {"cohens_d": 0.75}, 0.75, "SMD_or_diff"),
        ("increase", None, {"cohens_dz": 0.75}, 0.75, "SMD_or_diff"),
        ("increase", None, {"smd": 0.75}, 0.75, "SMD_or_diff"),
        ("increase", None, {"hedges_g": 0.75}, 0.75, "SMD_or_diff"),
        ("increase", None, {"log2_fold_change": 1.0}, 1.0, "SMD_or_diff"),
        ("increase", None, {"log2_fold_change": 1.0}, 1.0, None),
    ]
    for direction, mag, stats, obs, metric in cross_scale_cases:
        res = classify_claim_reproduction(
            direction, mag, stats, obs, 0.1,
            **{**EXACT_LINK, "effect_metric": metric},
        )
        assert res["reproduction_status"] == "not_computable", (mag, stats, metric, res)
        assert "not comparable" in res["detail"]

    # Declared raw difference on SMD_or_diff compares cleanly.
    r_raw = classify_claim_reproduction(
        "increase", None, {"mean_diff": 0.75}, 0.78, 0.15,
        **{**EXACT_LINK, "effect_metric": "SMD_or_diff"},
    )
    assert r_raw["reproduction_status"] == "reproduced_exact"
    assert r_raw["compared_quantity"] == "effect"

    # Unambiguous fold_change converts to log2FC; ambiguous fold_change refuses loudly (both increase and decrease).
    r_fc_up = classify_claim_reproduction("increase", None, {"fold_change": 4.0}, 2.02, 0.15, **EXACT_LINK)
    assert r_fc_up["reproduction_status"] == "reproduced_exact"
    r_fc_down = classify_claim_reproduction("decrease", None, {"fold_change": 0.5}, -1.0, 0.15, **EXACT_LINK)
    assert r_fc_down["reproduction_status"] == "reproduced_exact"
    for bad_dir, bad_fc in (("decrease", 2.0), ("increase", 0.5)):
        r_ambig = classify_claim_reproduction(bad_dir, None, {"fold_change": bad_fc}, -1.0 if bad_dir == "decrease" else 1.0, 0.15, **EXACT_LINK)
        assert r_ambig["reproduction_status"] == "not_computable"

    # F4: only unpaired two-group t-test with named test compares against m0_t; paired/one-sample/Hotelling/unnamed t_value refuse.
    for bad_stats in (
        {"test": "paired t-test", "statistic": 5.0},
        {"test": "one-sample t", "statistic": 5.0},
        {"test": "Hotelling's T-squared", "statistic": 25.0},
        {"test": "Mann-Whitney", "statistic": 12.0},
        {"t_value": 5.0},
    ):
        res = classify_claim_reproduction("increase", None, bad_stats, 1.0, 0.2, **EXACT_LINK)
        assert res["reproduction_status"] == "not_computable"
        assert res["compared_quantity"] is None

    r_t_unpaired = classify_claim_reproduction(
        "decrease", None, {"test": "two-sample t-test", "statistic": 5.0}, -1.0, 0.2, **EXACT_LINK
    )
    assert r_t_unpaired["compared_quantity"] == "t_statistic"
    assert r_t_unpaired["reproduction_status"] == "reproduced_exact"

    r_t_val = classify_claim_reproduction(
        "decrease", None, {"test": "two-sample t-test", "t_value": -5.0}, -1.0, 0.2, **EXACT_LINK
    )
    assert r_t_val["compared_quantity"] == "t_statistic"
    assert r_t_val["reproduction_status"] == "reproduced_exact"


def test_proxy_detection_model_status_and_input_guards() -> None:
    # B4: non-exact modality_match or context_match returns not_applicable even on same_experiment/proposed links.
    for overrides in (
        {"link_status": "proxy_only", "link_type": "same_experiment"},
        {"link_status": "proposed", "link_type": "same_paper_other_assay"},
        {"link_status": "proposed", "link_type": "independent_dataset"},
        {"link_status": "proposed", "link_type": "same_experiment", "modality_match": "different"},
        {"link_status": "proposed", "link_type": "same_experiment", "context_match": "parent_anatomy_or_bulk"},
    ):
        kw = {**EXACT_LINK, **overrides}
        res = classify_claim_reproduction("decrease", None, {"log2_fold_change": -1.35}, -1.35, 0.10, **kw)
        assert res["direction_agreement"] == "agrees"
        assert res["reproduction_status"] == "not_applicable", overrides

    # KAN-56: only model_status == "estimable" is judged; low_n_descriptive and estimable_normalization_uncertain -> not_computable.
    for mstatus in ("low_n_descriptive", "estimable_normalization_uncertain", "not_estimable_low_n"):
        res = classify_claim_reproduction(
            "decrease", None, {"log2_fold_change": -1.35}, -1.35, float("nan"),
            **{**EXACT_LINK, "model_status": mstatus},
        )
        assert res["direction_agreement"] == "not_comparable"
        assert res["reproduction_status"] == "not_computable"
        assert mstatus in res["detail"]

    # F1: numpy scalar floats/ints work cleanly; F2: measured False / np.False_ / 0 -> not_computable.
    r_np = classify_claim_reproduction(
        "decrease", None, {"log2_fold_change": -1.35}, np.float32(-1.35), np.float32(0.10), **EXACT_LINK
    )
    assert r_np["reproduction_status"] == "reproduced_exact"
    r_int = classify_claim_reproduction(
        "decrease", None, {"log2_fold_change": -1.0}, np.int64(-1), np.float32(0.10), **EXACT_LINK
    )
    assert r_int["reproduction_status"] == "reproduced_exact"

    for unmeasured in (False, np.False_, 0):
        res = classify_claim_reproduction(
            "decrease", None, {"log2_fold_change": -1.35}, -1.35, 0.10,
            **{**EXACT_LINK, "measured": unmeasured},
        )
        assert res["reproduction_status"] == "not_computable"
        assert "not measured" in res["detail"]

    # F10: bool, NaN/Inf numbers & strings, non-positive SE on t-stat, and non-comparable stats detail text.
    for bad_stats, obs_eff, obs_se in (
        ({"log2_fold_change": True}, 1.0, 0.1),
        ({"log2_fold_change": False}, 0.0, 0.1),
        ({"log2_fold_change": float("nan")}, 1.0, 0.1),
        ({"log2_fold_change": float("inf")}, 1.0, 0.1),
        ({"log2_fold_change": "nan"}, 1.0, 0.1),
        ({"log2_fold_change": "1e999"}, 1.0, 0.1),
        ({"log2_fold_change": "2-fold"}, 1.0, 0.1),
        ({"log2_fold_change": 1.0}, True, 0.1),
        ({"log2_fold_change": 1.0}, float("inf"), 0.1),
        ({"test": "t-test", "statistic": 5.0}, 1.0, 0.0),
        ({"test": "t-test", "statistic": 5.0}, 1.0, -0.2),
    ):
        res = classify_claim_reproduction("increase", None, bad_stats, obs_eff, obs_se, **EXACT_LINK)
        assert res["reproduction_status"] == "not_computable", (bad_stats, obs_eff, obs_se, res)

    # F3 & F8: non-comparable stats, absent stats, and missing/method claims have distinct detail messages.
    r_p_only = classify_claim_reproduction("decrease", None, {"p_value": 0.008}, -1.2, 0.1, **EXACT_LINK)
    assert r_p_only["reproduction_status"] == "not_computable"
    assert "statistics present, not comparable" in r_p_only["detail"]
    r_absent = classify_claim_reproduction("decrease", None, None, -1.2, 0.1, **EXACT_LINK)
    assert r_absent["reproduction_status"] == "not_computable"
    assert r_absent["detail"] == "no quantitative claimed statistics"
    r_missing_cl = _link_reproduction(None, None, {"link_status": "proposed", "link_type": "same_experiment"})
    assert r_missing_cl["reproduction_status"] == "not_computable"
    assert "missing or method_performance" in r_missing_cl["detail"]


@pytest.mark.slow
def test_demo_claims_and_question_view_report_reproduction_status(tmp_path: Path) -> None:
    vdir = tmp_path / "vectors"
    run_dataset_models(DEMO_ROOT / "datasets" / "GSE_DEMO_01", out_dir=vdir, repo_root=DEMO_ROOT, execute_untrusted=True)
    db = tmp_path / "a4b.sqlite"
    summary = compile_map(vdir, db, repo_root=REPO_ROOT, include_examples=True)
    assert summary["link_reproduction_counts"]["approximate_reconstruction"] == 2
    assert summary["link_reproduction_counts"]["not_applicable"] >= 1
    assert sum(summary["link_reproduction_counts"].values()) == 6

    conn = sqlite3.connect(db)
    try:
        demo_claims = {
            cid: (mag, json.loads(rs) if rs else None)
            for cid, mag, rs in conn.execute(
                "SELECT claim_id, magnitude, reported_stats_json FROM claims WHERE paper_id = 'PMC0000001'"
            )
        }
        demo_links = {
            cid: (da, rs)
            for cid, da, rs in conn.execute(
                "SELECT claim_id, direction_agreement, reproduction_status FROM links WHERE paper_id = 'PMC0000001'"
            )
        }
    finally:
        conn.close()

    assert demo_claims["PMC0000001.c01"] == (
        -1.35,
        {"df": 8, "n_per_group": 5, "p_value": 0.00013, "statistic": -6.82, "test": "t-test"},
    )
    assert demo_claims["PMC0000001.c02"] == (
        -1.10,
        {"df": 8, "n_per_group": 5, "p_value": 0.00065, "statistic": -5.4, "test": "t-test"},
    )
    assert demo_claims["PMC0000001.c03"] == (None, {"n_per_group": 4, "p_value": 0.008})

    assert demo_links == {
        "PMC0000001.c01": ("agrees", "approximate_reconstruction"),
        "PMC0000001.c02": ("agrees", "approximate_reconstruction"),
        "PMC0000001.c03": ("agrees", "not_applicable"),
    }

    view = render_question_view(db)
    assert "PMC0000001.c01" in view and "Reproduction: [approximate_reconstruction]" in view
    assert "PMC0000001.c03" in view and "Reproduction: [not_applicable]" in view
    # F7: PMC10724693.c12 has no observations in vdir yet must still appear in section 2 of the question view.
    assert "PMC10724693.c12" in view


@pytest.mark.slow
def test_compile_map_float32_boundaries_proxy_modality_and_low_n(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("registry", "schema"):
        (repo / name).symlink_to(REPO_ROOT / name, target_is_directory=True)

    p_dst = repo / "papers" / "PMC_SYN" / "PMC0000001"
    shutil.copytree(DEMO_ROOT / "papers" / "PMC_DEMO" / "PMC0000001", p_dst)
    cdoc = yaml.safe_load((p_dst / "claims.yaml").read_text(encoding="utf-8"))
    # c01: exact 10% float32 boundary test (-1.35 reported vs float32(-1.485));
    # c02: exact 50% float32 boundary test (-1.35 reported vs float32(-2.025));
    # c03: relabelled proposed/same_experiment while keeping modality_match=different & context_match=parent_anatomy_or_bulk (B4).
    cdoc["claims"][0]["magnitude"] = None
    cdoc["claims"][0]["reported_stats"] = {"log2_fold_change": -1.35}
    cdoc["claims"][1]["magnitude"] = None
    cdoc["claims"][1]["reported_stats"] = {"log2_fold_change": -1.35}
    cdoc["claims"][2]["magnitude"] = None
    cdoc["claims"][2]["reported_stats"] = {"log2_fold_change": -1.35}
    (p_dst / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")

    ldoc = yaml.safe_load((p_dst / "links.yaml").read_text(encoding="utf-8"))
    ldoc["links"][2]["link_status"] = "proposed"
    ldoc["links"][2]["link_type"] = "same_experiment"
    (p_dst / "links.yaml").write_text(yaml.safe_dump(ldoc, sort_keys=False), encoding="utf-8")

    # Add a format 0.1 paper to verify v0.1 reported_stats_json compilation & empty-obs rendering.
    shutil.copytree(REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.1" / "papers" / "PMC1072", repo / "papers" / "PMC1072")

    d_dst = repo / "datasets" / "GSE_DEMO_01"
    shutil.copytree(DEMO_ROOT / "datasets" / "GSE_DEMO_01", d_dst)
    vdir = tmp_path / "vectors"
    run_dataset_models(d_dst, out_dir=vdir, repo_root=repo, execute_untrusted=True)

    vec = vdir / "GSE_DEMO_01.rapa_vs_veh_liver.parquet"
    obs = pd.read_parquet(vec)
    m0_c01 = (obs["model_id"] == "m0_author") & (obs["feature_id"] == "ENSMUSG00000029752")
    m0_c02 = (obs["model_id"] == "m0_author") & (obs["feature_id"] == "ENSMUSG00000038508")
    obs.loc[m0_c01, "effect"] = np.float32(-1.485)
    obs.loc[m0_c02, "effect"] = np.float32(-2.025)
    obs.to_parquet(vec)

    db = tmp_path / "a4b.sqlite"
    summary = compile_map(vdir, db, repo_root=repo)
    assert summary["link_reproduction_counts"]["reproduced_exact"] == 1
    assert summary["link_reproduction_counts"]["approximate_reconstruction"] == 1

    conn = sqlite3.connect(db)
    try:
        v01_stats = conn.execute(
            "SELECT reported_stats_json FROM claims WHERE claim_id = 'PMC10724693.c01'"
        ).fetchone()[0]
        assert json.loads(v01_stats)["test"] == "t-test"

        links = {
            cid: (da, rs)
            for cid, da, rs in conn.execute(
                "SELECT claim_id, direction_agreement, reproduction_status FROM links WHERE paper_id = 'PMC0000001'"
            )
        }
    finally:
        conn.close()

    assert links == {
        "PMC0000001.c01": ("agrees", "reproduced_exact"),
        "PMC0000001.c02": ("agrees", "approximate_reconstruction"),
        "PMC0000001.c03": ("agrees", "not_applicable"),
    }

    # Now mark c01 m0 as low_n_descriptive (NaN effect/SE) and c02 m0 as estimable_normalization_uncertain (KAN-56 / F9).
    obs.loc[m0_c01, "model_status"] = "low_n_descriptive"
    obs.loc[m0_c01, "effect"] = np.float32(np.nan)
    obs.loc[m0_c01, "std_error"] = np.float32(np.nan)
    obs.loc[m0_c02, "model_status"] = "estimable_normalization_uncertain"
    obs.to_parquet(vec)

    db_low_n = tmp_path / "a4b_low_n.sqlite"
    compile_map(vdir, db_low_n, repo_root=repo)
    conn = sqlite3.connect(db_low_n)
    try:
        low_n_links = {
            cid: (da, rs, det)
            for cid, da, rs, det in conn.execute(
                "SELECT claim_id, direction_agreement, reproduction_status, reproduction_detail FROM links WHERE paper_id = 'PMC0000001'"
            )
        }
    finally:
        conn.close()
    assert low_n_links["PMC0000001.c01"][:2] == ("not_comparable", "not_computable")
    assert "low_n_descriptive" in low_n_links["PMC0000001.c01"][2]
    assert low_n_links["PMC0000001.c02"][:2] == ("not_comparable", "not_computable")
    assert "estimable_normalization_uncertain" in low_n_links["PMC0000001.c02"][2]

    view_low_n = render_question_view(db_low_n)
    assert "m0=low_n_descriptive" in view_low_n
    assert "Reproduction: [not_computable]" in view_low_n

    # Empty vectors compile -> observations table absent; render_question_view must still render links cleanly (F7).
    empty_vdir = tmp_path / "empty_vectors"
    empty_vdir.mkdir()
    db_empty = tmp_path / "a4b_empty.sqlite"
    compile_map(empty_vdir, db_empty, repo_root=repo)
    empty_view = render_question_view(db_empty)
    assert "PMC0000001.c01" in empty_view and "Reproduction: [not_computable]" in empty_view


@pytest.mark.slow
def test_compile_map_preserves_numeric_magnitude_when_other_papers_have_text_magnitude(tmp_path: Path) -> None:
    """SQLite claims.magnitude must keep numeric values as floats even when another paper has string magnitude."""
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("registry", "schema"):
        (repo / name).symlink_to(REPO_ROOT / name, target_is_directory=True)

    p1 = repo / "papers" / "PMC_SYN" / "PMC0000001"
    shutil.copytree(DEMO_ROOT / "papers" / "PMC_DEMO" / "PMC0000001", p1)

    p2 = repo / "papers" / "PMC_SYN" / "PMC0000002"
    shutil.copytree(DEMO_ROOT / "papers" / "PMC_DEMO" / "PMC0000001", p2)
    p2_yaml = yaml.safe_load((p2 / "paper.yaml").read_text(encoding="utf-8"))
    p2_yaml["paper_id"] = "PMC0000002"
    p2_yaml["pmcid"] = "PMC0000002"
    p2_yaml["doi"] = "10.0000/test-pmc0000002"
    p2_yaml["title"] = "Text magnitude companion paper"
    (p2 / "paper.yaml").write_text(yaml.safe_dump(p2_yaml, sort_keys=False), encoding="utf-8")
    (p2 / "experiments.yaml").write_text(
        (p2 / "experiments.yaml").read_text(encoding="utf-8").replace("PMC0000001", "PMC0000002"),
        encoding="utf-8",
    )
    p2_claims = yaml.safe_load(
        (p2 / "claims.yaml").read_text(encoding="utf-8").replace("PMC0000001", "PMC0000002")
    )
    p2_claims["claims"][0]["magnitude"] = "about half of control"
    (p2 / "claims.yaml").write_text(yaml.safe_dump(p2_claims, sort_keys=False), encoding="utf-8")
    p2_links_path = p2 / "links.yaml"
    if p2_links_path.exists():
        p2_links_path.write_text(
            p2_links_path.read_text(encoding="utf-8").replace("PMC0000001", "PMC0000002"),
            encoding="utf-8",
        )

    empty_vdir = tmp_path / "vectors"
    empty_vdir.mkdir()
    db = tmp_path / "mixed_mag.sqlite"
    compile_map(empty_vdir, db, repo_root=repo)
    conn = sqlite3.connect(db)
    try:
        rows = dict(conn.execute("SELECT claim_id, magnitude FROM claims").fetchall())
    finally:
        conn.close()
    assert rows["PMC0000001.c01"] == -1.35 and isinstance(rows["PMC0000001.c01"], float)
    assert rows["PMC0000002.c01"] == "about half of control"
