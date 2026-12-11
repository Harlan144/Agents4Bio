"""KAN-140: recomputed evidence under the disease view, agreement rule, and GSE229552 static checks."""

from __future__ import annotations

import copy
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

from a4b.checker import check_dataset_dir, check_paper_dir  # noqa: E402
from a4b.cli import main  # noqa: E402  (loads sqlite3 before pyarrow)
import a4b.disease_view as dv_mod  # noqa: E402
from a4b.disease_view import (  # noqa: E402
    CLAIM_LAYER,
    CURATED_GENETIC_SOURCES,
    _sex_caveat_and_sanitized_flags,
    classify_recomputed_link,
    disease_view,
    render_disease_view,
)
from a4b.imports import LAYERS, strictest  # noqa: E402
from a4b.paper_check_v02 import check_entry as check_v02_entry  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate as validate_v02, validate_entry as validate_v02_entry  # noqa: E402

import pyarrow as pa  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    SYNTH_DISEASE,
    SYNTH_GENE_B,
    SYNTH_GENE_C,
    SYNTH_GENE_E,
    SYNTH_GENE_Q,
    SYNTH_GENE_R,
    SYNTH_MOUSE_B,
    SYNTH_MOUSE_R,
    stage_synth_kan129_papers,
)

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
KAN129_PAPERS = REPO_ROOT / "tests" / "fixtures" / "kan129_papers"
PID = "PMC9900129"
DISEASE = SYNTH_DISEASE
OTHER_DISEASE = "MONDO:0004691"
TSC1_MOUSE, TSC1 = SYNTH_MOUSE_B, SYNTH_GENE_B
MTOR_MOUSE, MTOR = SYNTH_MOUSE_R, SYNTH_GENE_R
PTGS2 = SYNTH_GENE_Q
VHL = SYNTH_GENE_E
FKBP1A = SYNTH_GENE_C

# Clearly synthetic IDs for all synthetic unit tests (never pair real accessions/genes with invented numbers).
SYNTH_CONTRAST = "GSE_SYNTH_140.knockout_vs_ctrl"
SYNTH_OTHER_CONTRAST = "GSE_SYNTH_140.other_contrast"
FAKE_G001 = "FAKE_G001"
FAKE_G002 = "FAKE_G002"
FAKE_G003 = "FAKE_G003"
FAKE_G004 = "FAKE_G004"
FAKE_MISSING = "FAKE_MISSING_999"

# Real IDs used ONLY in static checks of the real committed GSE229552 / PMC10724693 files and pinned-contrast guard.
REAL_CONTRAST = "GSE229552.tsc2_mut_vs_wt_nsc"
REAL_SPARCL1 = "ENSMUSG00000029309"
REAL_ALDOC = "ENSMUSG00000017390"
REAL_CKB = "ENSMUSG00000001270"


pytestmark = pytest.mark.usefixtures("no_network", "patch_synth_registry")

@pytest.fixture(scope="module")
def reg(synth_reg: Registry) -> Registry:
    return synth_reg

@pytest.fixture(scope="module")
def views(views_dir_all: Path) -> Path:
    return views_dir_all

def _make_model_row(
    feature_id: str,
    model_id: str,
    effect: float,
    std_error: float = 0.25,
    p_value: float = 0.005,
    q_value: float = 0.20,
    n_case: int = 3,
    n_ref: int = 3,
    model_status: str = "estimable",
    effect_metric: str = "log2FC",
    normalization_method: str = "log2p1_declared_normalized_counts",
    normalization_flag: str = "totals_differ_between_arms",
    measured: bool = True,
    contrast_id: str = SYNTH_CONTRAST,
    exact_float64: bool = False,
) -> dict:
    cast = float if exact_float64 else np.float32
    return {
        "contrast_id": contrast_id,
        "model_id": model_id,
        "model_status": model_status,
        "feature_id": feature_id,
        "feature_type": "molecular_or_trait",
        "effect": cast(effect),
        "effect_metric": effect_metric,
        "std_error": cast(std_error),
        "p_value": cast(p_value),
        "q_value": cast(q_value),
        "z_stat": cast(0.0),
        "n_units_case": np.int32(n_case),
        "n_units_ref": np.int32(n_ref),
        "n_eff": cast((4.0 * n_case * n_ref) / max(n_case + n_ref, 1)),
        "mean_abundance": cast(5.0),
        "fraction_detected_case": cast(1.0),
        "fraction_detected_ref": cast(1.0),
        "hurdle_p_value": cast(1.0),
        "measured": measured,
        "normalization_method": normalization_method,
        "normalization_flag": normalization_flag,
        "normalization_detail": "synthetic test",
    }


def _make_contrast_df(
    gene_specs: dict[str, dict],
    n_bg: int = 199,
    n_case: int = 3,
    n_ref: int = 3,
    norm_flag: str = "totals_differ_between_arms",
    contrast_id: str = SYNTH_CONTRAST,
    exact_float64: bool = False,
) -> pd.DataFrame:
    rows: list[dict] = []
    bg_effects = np.linspace(-2.0, 2.0, n_bg) if n_bg else np.array([])
    for i, eff in enumerate(bg_effects):
        fid = f"BG_{i:04d}"
        for mid, status in (
            ("m0_author", "estimable"),
            ("m1_replicate_adjusted", "estimable"),
            ("m2_composition_adjusted", "not_estimable_no_marker"),
        ):
            val = float(eff) if status == "estimable" else float("nan")
            rows.append(
                _make_model_row(
                    fid, mid, val, p_value=0.5 if status == "estimable" else float("nan"),
                    n_case=n_case, n_ref=n_ref, model_status=status,
                    normalization_flag=norm_flag, contrast_id=contrast_id,
                    exact_float64=exact_float64,
                )
            )
    for fid, spec in gene_specs.items():
        for mid in ("m0_author", "m1_replicate_adjusted", "m2_composition_adjusted"):
            mspec = spec.get(mid)
            if mspec is None:
                rows.append(
                    _make_model_row(
                        fid, mid, float("nan"), std_error=float("nan"), p_value=float("nan"),
                        q_value=float("nan"), n_case=n_case, n_ref=n_ref,
                        model_status="not_estimable_no_marker", normalization_flag=norm_flag,
                        contrast_id=contrast_id, exact_float64=exact_float64,
                    )
                )
            else:
                rows.append(
                    _make_model_row(
                        fid, mid,
                        effect=mspec.get("effect", float("nan")),
                        std_error=mspec.get("std_error", 0.25),
                        p_value=mspec.get("p_value", 0.005),
                        q_value=mspec.get("q_value", 0.20),
                        n_case=mspec.get("n_case", n_case),
                        n_ref=mspec.get("n_ref", n_ref),
                        model_status=mspec.get("model_status", "estimable"),
                        effect_metric=mspec.get("effect_metric", "log2FC"),
                        normalization_flag=mspec.get("normalization_flag", norm_flag),
                        measured=mspec.get("measured", True),
                        contrast_id=contrast_id,
                        exact_float64=exact_float64,
                    )
                )
    return pd.DataFrame(rows)


def _claim(
    claim_id: str = "PMC9900129.c01",
    direction: str = "decrease",
    feature_id: str = FAKE_G001,
    quote: str = "Synthetic gene was downregulated in mutant cells.",
    target: str = TSC1_MOUSE,
    context_id: str = "ctx_kidney_tsc1_ko",
    backed_by: list[str] | None = None,
    qualifiers: dict | None = None,
) -> dict:
    return {
        "claim_id": claim_id,
        "subject": {"type": "perturbation", "kind": "knockout", "target": target},
        "predicate": "decreases" if direction == "decrease" else "increases",
        "object": {"type": "gene", "id": feature_id},
        "direction": direction,
        "magnitude": None,
        "context_id": context_id,
        "qualifiers": qualifiers or {},
        "claim_type": "quantitative_result",
        "asserted_strength": "causal",
        "author_certainty": "demonstrated",
        "backed_by": backed_by or ["PMC9900129.e01"],
        "reported_stats": None,
        "locator": {"section": "Results", "figure_or_table": "Figure 1", "quote": quote},
    }


def _link(
    claim_id: str = "PMC9900129.c01",
    feature_id: str = FAKE_G001,
    link_status: str = "proposed",
    link_type: str = "same_experiment",
    context_match: str = "exact",
    modality_match: str = "same",
    contrast_id: str = SYNTH_CONTRAST,
    notes: str | None = None,
) -> dict:
    return {
        "claim_id": claim_id,
        "contrast_id": contrast_id,
        "link_status": link_status,
        "link_type": link_type,
        "variable_match": "exact",
        "context_match": context_match,
        "modality_match": modality_match,
        "feature_id": feature_id,
        "notes": notes,
    }


# 1. Agreement labels, strict p < alpha boundary, alpha_source default, rank cuts, low power


def test_agreement_labels_directional_and_strict_bonferroni_boundary(reg):
    """Covers agrees, same direction (not distinguishable from zero), opposite direction, no support,
    strict p < alpha boundary (kills agrees_p_le_alpha), and default alpha_source='link_count'."""
    alpha_4 = 0.05 / 4  # exact float64 = 0.0125
    df = _make_contrast_df(
        {
            FAKE_G001: {
                "m0_author": {"effect": -2.5, "p_value": 0.004, "q_value": 0.25},
                "m1_replicate_adjusted": {"effect": -2.5, "p_value": 0.004, "q_value": 0.25},
            },
            FAKE_G002: {
                # Same direction, p=0.025 (<0.05 unadjusted, >= 0.05/3 Bonferroni)
                "m0_author": {"effect": -0.8, "p_value": 0.025},
                "m1_replicate_adjusted": {"effect": -0.8, "p_value": 0.025},
            },
            FAKE_G003: {
                # Opposite direction, p < 0.05/3
                "m0_author": {"effect": +2.1, "p_value": 0.001},
                "m1_replicate_adjusted": {"effect": +2.1, "p_value": 0.001},
            },
            FAKE_G004: {
                # Opposite direction, p >= 0.05/3
                "m0_author": {"effect": +0.6, "p_value": 0.07},
                "m1_replicate_adjusted": {"effect": +0.6, "p_value": 0.07},
            },
            "FAKE_EQ_SAME": {
                # Exact boundary p == alpha (0.0125): strict p < alpha must NOT agree
                "m0_author": {"effect": -1.5, "p_value": alpha_4},
                "m1_replicate_adjusted": {"effect": -1.5, "p_value": alpha_4},
            },
            "FAKE_EQ_OPP": {
                # Exact boundary p == alpha (0.0125) on opposite sign: must be 'no support', not 'opposite direction'
                "m0_author": {"effect": +1.5, "p_value": alpha_4},
                "m1_replicate_adjusted": {"effect": +1.5, "p_value": alpha_4},
            },
        },
        n_case=3,
        n_ref=3,
        exact_float64=True,
    )

    ev_agrees = classify_recomputed_link(_claim("c1", "decrease", FAKE_G001), _link("c1", FAKE_G001), df, [], 3, reg)
    assert ev_agrees["agreement_label"] == "agrees"
    assert ev_agrees["alpha"] == pytest.approx(0.05 / 3)
    assert ev_agrees["alpha_source"] == "link_count"  # kills r3_alpha_source_default_prereg
    assert ev_agrees["test_sidedness"] == "two-sided"
    assert ev_agrees["test_name"] == "two-sided pooled-variance t, df 4, n 3 vs 3"
    assert ev_agrees["low_power_note"] == "low-powered (n=3 vs 3)"

    ev_weak = classify_recomputed_link(_claim("c2", "decrease", FAKE_G002), _link("c2", FAKE_G002), df, [], 3, reg)
    assert ev_weak["agreement_label"] == "same direction, not distinguishable from zero at this sample size"

    ev_opp = classify_recomputed_link(_claim("c3", "decrease", FAKE_G003), _link("c3", FAKE_G003), df, [], 3, reg)
    assert ev_opp["agreement_label"] == "opposite direction"

    ev_nosup = classify_recomputed_link(_claim("c4", "decrease", FAKE_G004), _link("c4", FAKE_G004), df, [], 3, reg)
    assert ev_nosup["agreement_label"] == "no support"

    # Strict p < alpha boundary tests (exact p == 0.05/4 = 0.0125)
    ev_eq_same = classify_recomputed_link(
        _claim("c_eq1", "decrease", "FAKE_EQ_SAME"), _link("c_eq1", "FAKE_EQ_SAME"), df, [], 4, reg
    )
    assert ev_eq_same["models"]["m1_replicate_adjusted"]["p_value"] == alpha_4
    assert ev_eq_same["agreement_label"] == "same direction, not distinguishable from zero at this sample size"

    ev_eq_opp = classify_recomputed_link(
        _claim("c_eq2", "decrease", "FAKE_EQ_OPP"), _link("c_eq2", "FAKE_EQ_OPP"), df, [], 4, reg
    )
    assert ev_eq_opp["models"]["m1_replicate_adjusted"]["p_value"] == alpha_4
    assert ev_eq_opp["agreement_label"] == "no support"

    # Increase claim flips sign expectation symmetrically
    ev_inc = classify_recomputed_link(_claim("c5", "increase", FAKE_G003), _link("c5", FAKE_G003), df, [], 3, reg)
    assert ev_inc["agreement_label"] == "agrees"


def test_model_dependent_when_estimable_models_disagree_in_sign(reg):
    df = _make_contrast_df(
        {
            FAKE_G001: {
                "m0_author": {"effect": -1.4, "p_value": 0.002},
                "m1_replicate_adjusted": {"effect": +0.6, "p_value": 0.04},
                "m2_composition_adjusted": None,
            },
            FAKE_G002: {
                "m0_author": {"effect": -1.1, "p_value": 0.003},
                "m1_replicate_adjusted": {"effect": -0.9, "p_value": 0.004},
                "m2_composition_adjusted": {"effect": +0.3, "p_value": 0.25},
            },
        },
        n_case=3,
        n_ref=3,
    )
    ev1 = classify_recomputed_link(_claim("c1", "decrease", FAKE_G001), _link("c1", FAKE_G001), df, [], 3, reg)
    assert ev1["agreement_label"] == "model-dependent"
    assert ev1["models"]["m0_author"]["effect"] == pytest.approx(-1.4, abs=1e-4)
    assert ev1["models"]["m1_replicate_adjusted"]["effect"] == pytest.approx(+0.6, abs=1e-4)
    assert ev1["models"]["m2_composition_adjusted"]["model_status"] == "not_estimable_no_marker"
    assert ev1["low_power_note"] == "low-powered (n=3 vs 3)"

    ev2 = classify_recomputed_link(_claim("c2", "decrease", FAKE_G002), _link("c2", FAKE_G002), df, [], 3, reg)
    assert ev2["agreement_label"] == "model-dependent"
    assert set(ev2["models"]) == {"m0_author", "m1_replicate_adjusted", "m2_composition_adjusted"}
    assert ev2["models"]["m2_composition_adjusted"]["effect"] == pytest.approx(+0.3, abs=1e-4)


def test_not_testable_cases(reg):
    base_df = _make_contrast_df(
        {
            FAKE_G001: {
                "m0_author": {"effect": -2.0, "p_value": 0.001, "model_status": "estimable_normalization_uncertain",
                              "normalization_flag": "large_one_way_shift"},
                "m1_replicate_adjusted": {"effect": -2.0, "p_value": 0.001, "model_status": "estimable_normalization_uncertain",
                                          "normalization_flag": "large_one_way_shift"},
            },
            FAKE_G002: {
                "m0_author": {"effect": float("nan"), "p_value": float("nan"), "measured": False},
                "m1_replicate_adjusted": {"effect": float("nan"), "p_value": float("nan"), "measured": False},
            },
            FAKE_G003: {
                "m0_author": {"effect": -1.5, "p_value": 0.002, "effect_metric": "not_testable"},
                "m1_replicate_adjusted": {"effect": -1.5, "p_value": 0.002, "effect_metric": "not_testable"},
            },
            FAKE_G004: {
                "m0_author": {"effect": -1.5, "p_value": 0.002},
                "m1_replicate_adjusted": {"effect": -1.5, "p_value": 0.002},
            },
        },
        n_case=3,
        n_ref=3,
    )

    ev = classify_recomputed_link(_claim("c0", "decrease", FAKE_G001), _link("c0", FAKE_G001), None, [], 1, reg)
    assert ev["agreement_label"] == "not testable" and "not found" in ev["not_testable_reason"]

    ev = classify_recomputed_link(
        _claim("c1", "decrease", "UNRESOLVED:SynthGene"), _link("c1", "UNRESOLVED:SynthGene"), base_df, [], 1, reg
    )
    assert ev["agreement_label"] == "not testable" and "unmapped" in ev["not_testable_reason"]
    assert ev["low_power_note"] == "low-powered (n=3 vs 3)"

    ev = classify_recomputed_link(_claim("c2", "decrease", FAKE_MISSING), _link("c2", FAKE_MISSING), base_df, [], 1, reg)
    assert ev["agreement_label"] == "not testable" and "missing" in ev["not_testable_reason"]
    assert ev["low_power_note"] == "low-powered (n=3 vs 3)"

    ev = classify_recomputed_link(_claim("c3", "decrease", FAKE_G001), _link("c3", FAKE_G001), base_df, [], 1, reg)
    assert ev["agreement_label"] == "not testable" and "normalization flagged uncertain" in ev["not_testable_reason"]

    ev = classify_recomputed_link(_claim("c4", "decrease", FAKE_G002), _link("c4", FAKE_G002), base_df, [], 1, reg)
    assert ev["agreement_label"] == "not testable" and "not measured" in ev["not_testable_reason"]

    ev = classify_recomputed_link(_claim("c5", "decrease", FAKE_G003), _link("c5", FAKE_G003), base_df, [], 1, reg)
    assert ev["agreement_label"] == "not testable" and "not testable" in ev["not_testable_reason"]

    ev = classify_recomputed_link(_claim("c6", "bidirectional", FAKE_G004), _link("c6", FAKE_G004), base_df, [], 1, reg)
    assert ev["agreement_label"] == "not testable" and "not directional" in ev["not_testable_reason"]

    ev_tot = classify_recomputed_link(_claim("c7", "decrease", FAKE_G004), _link("c7", FAKE_G004), base_df, [], 1, reg)
    assert ev_tot["agreement_label"] == "agrees"
    assert ev_tot["normalization_flag"] == "totals_differ_between_arms"
    assert any("totals_differ_between_arms" in f for f in ev_tot["receipt_flags"])


def test_proxy_prefix_and_no_reproduction_wording(reg):
    df = _make_contrast_df(
        {
            FAKE_G001: {
                "m0_author": {"effect": -2.6, "p_value": 0.003},
                "m1_replicate_adjusted": {"effect": -2.6, "p_value": 0.003},
            },
            FAKE_G002: {
                "m0_author": {"effect": +2.1, "p_value": 0.001},
                "m1_replicate_adjusted": {"effect": +2.1, "p_value": 0.001},
            },
            FAKE_G003: {
                "m0_author": {"effect": +0.9, "p_value": 0.067},
                "m1_replicate_adjusted": {"effect": +0.9, "p_value": 0.067},
            },
        },
        n_case=3,
        n_ref=3,
    )
    direct = classify_recomputed_link(
        _claim("c1", "decrease", FAKE_G001), _link("c1", FAKE_G001, link_status="proposed", link_type="same_experiment"), df, [], 3, reg
    )
    confirmed = classify_recomputed_link(
        _claim("c1b", "decrease", FAKE_G001),
        _link("c1b", FAKE_G001, link_status="rubric_confirmed", link_type="same_experiment"),
        df, [], 3, reg,
    )
    proxy_opp = classify_recomputed_link(
        _claim("c2", "decrease", FAKE_G002),
        _link("c2", FAKE_G002, link_status="proxy_only", link_type="same_paper_other_assay", context_match="sibling", modality_match="different"),
        df, [], 3, reg,
    )
    proxy_nosup = classify_recomputed_link(
        _claim("c3", "decrease", FAKE_G003),
        _link("c3", FAKE_G003, link_status="proxy_only", link_type="same_paper_other_assay", context_match="sibling", modality_match="different"),
        df, [], 3, reg,
    )
    proxy_type = classify_recomputed_link(
        _claim("c4", "decrease", FAKE_G001),
        _link("c4", FAKE_G001, link_status="proposed", link_type="proxy", context_match="sibling", modality_match="different"),
        df, [], 3, reg,
    )

    assert direct["agreement_label"] == "agrees" and not direct["is_proxy"]
    assert confirmed["agreement_label"] == "agrees" and not confirmed["is_proxy"]
    assert proxy_opp["agreement_label"] == "proxy: opposite direction" and proxy_opp["is_proxy"]
    assert proxy_nosup["agreement_label"] == "proxy: no support" and proxy_nosup["is_proxy"]
    assert proxy_type["agreement_label"] == "proxy: agrees" and proxy_type["is_proxy"]
    for ev in (direct, confirmed, proxy_opp, proxy_nosup, proxy_type):
        assert "reproduc" not in ev["agreement_label"].lower()


def test_extreme_rank_check_thresholds_1pct_1p5pct_5pct_outside(reg):
    """Exact rank boundary tests on 200 estimable features:
    rank 2/200 (1.0%) -> recovered (agrees);
    rank 3/200 (1.5%) -> partly (kills rank_cut_2pct mutant);
    rank 10/200 (5.0%) -> partly;
    rank 11/200 (5.5%) -> not recovered (NEVER agrees)."""
    quote = "Synthetic transcript was one of the most significantly down-regulated transcripts."

    def at_rank(r: int, p_val: float = 0.001, **link_kw):
        eff = -2.0 + 4.0 * (r - 1.5) / 198.0
        df = _make_contrast_df(
            {FAKE_G001: {"m0_author": {"effect": eff, "p_value": p_val}, "m1_replicate_adjusted": {"effect": eff, "p_value": p_val}}},
            n_bg=199,
        )
        return classify_recomputed_link(_claim("c1", "decrease", FAKE_G001, quote=quote), _link("c1", FAKE_G001, **link_kw), df, [], 3, reg)

    ev_r2 = at_rank(2)
    assert ev_r2["rank_check"] == {"tail": "most_negative", "rank": 2, "n_estimable": 200, "percentile": 1.0, "status": "recovered"}
    assert ev_r2["agreement_label"] == "agrees"

    # 1.5% MUST be 'partly', NOT 'recovered' (kills pct <= 2.0 mutant)
    ev_r3 = at_rank(3)
    assert ev_r3["rank_check"] == {"tail": "most_negative", "rank": 3, "n_estimable": 200, "percentile": 1.5, "status": "partly"}
    assert ev_r3["agreement_label"] == "partly recovered (direction matches, p 0.0010, two-sided pooled-variance t, df 4, n 3 vs 3)"

    ev_r10 = at_rank(10)
    assert ev_r10["rank_check"] == {"tail": "most_negative", "rank": 10, "n_estimable": 200, "percentile": 5.0, "status": "partly"}
    assert ev_r10["agreement_label"] == "partly recovered (direction matches, p 0.0010, two-sided pooled-variance t, df 4, n 3 vs 3)"

    ev_r11 = at_rank(11, p_val=0.0039)
    assert ev_r11["rank_check"] == {"tail": "most_negative", "rank": 11, "n_estimable": 200, "percentile": 5.5, "status": "not recovered"}
    assert ev_r11["directional_label"] == "agrees"
    assert ev_r11["agreement_label"] == "not recovered (direction matches, p 0.0039, two-sided pooled-variance t, df 4, n 3 vs 3)"

    # Proxy extreme-rank claim keeps the 'proxy: ' prefix
    ev_r11_proxy = at_rank(11, p_val=0.0039, link_status="proxy_only", link_type="same_paper_other_assay")
    assert ev_r11_proxy["agreement_label"] == (
        "proxy: not recovered (direction matches, p 0.0039, two-sided pooled-variance t, df 4, n 3 vs 3)"
    )

    # Non-extreme claim gets rank_check=None and plain 'agrees'
    df_out = _make_contrast_df(
        {FAKE_G001: {"m0_author": {"effect": -1.60, "p_value": 0.0039}, "m1_replicate_adjusted": {"effect": -1.60, "p_value": 0.0039}}},
        n_bg=199,
    )
    ev_plain = classify_recomputed_link(
        _claim("c2", "decrease", FAKE_G001, quote="Synthetic gene was downregulated."), _link("c2", FAKE_G001), df_out, [], 3, reg
    )
    assert ev_plain["rank_check"] is None
    assert ev_plain["agreement_label"] == "agrees"


def test_low_power_note_threshold(reg):
    df_low = _make_contrast_df(
        {FAKE_G001: {"m0_author": {"effect": -2.5, "p_value": 0.001}, "m1_replicate_adjusted": {"effect": -2.5, "p_value": 0.001}}},
        n_case=3, n_ref=5,
    )
    ev_low = classify_recomputed_link(_claim("c1", "decrease", FAKE_G001), _link("c1", FAKE_G001), df_low, [], 1, reg)
    assert ev_low["low_power_note"] == "low-powered (n=3 vs 5)"

    df_ok = _make_contrast_df(
        {FAKE_G001: {"m0_author": {"effect": -2.5, "p_value": 0.001}, "m1_replicate_adjusted": {"effect": -2.5, "p_value": 0.001}}},
        n_case=4, n_ref=4,
    )
    ev_ok = classify_recomputed_link(_claim("c1", "decrease", FAKE_G001), _link("c1", FAKE_G001), df_ok, [], 1, reg)
    assert ev_ok["low_power_note"] is None


# 2. End-to-end disease_view integration, receipt validation, thresholds, gene_only & exclusions, sex edge cases


def _write_vectors(
    tmp_path: Path,
    df: pd.DataFrame,
    soft_flags: list[str],
    contrast_id: str = SYNTH_CONTRAST,
    receipt_overrides: dict | None = None,
) -> Path:
    vdir = tmp_path / "vectors"
    vdir.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pandas(df, preserve_index=False), vdir / f"{contrast_id}.parquet")
    receipt: dict = {
        "dataset_id": contrast_id.split(".")[0],
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "soft_flags": soft_flags,
        "info": {"n_samples": 6},
        "vector_files": [f"{contrast_id}.parquet", f"{SYNTH_OTHER_CONTRAST}.parquet"],
        "tables_sha256": {},
    }
    if receipt_overrides:
        receipt.update(receipt_overrides)
    (vdir / "receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    return vdir


def _build_paper_dir(
    tmp_path: Path,
    claims: list[dict],
    links: list[dict],
    disease_state: str | None,
    assay: str | None = None,
) -> Path:
    papers_root = stage_synth_kan129_papers(tmp_path, claims=claims, context={"disease_state": disease_state})
    dest = papers_root / PID
    if assay is not None:
        exp_doc = yaml.safe_load((dest / "experiments.yaml").read_text(encoding="utf-8"))
        exp_doc["experiments"][0]["assay"] = assay
        (dest / "experiments.yaml").write_text(yaml.safe_dump(exp_doc), encoding="utf-8")

    links_doc = {"schema_version": "0.1", "paper_id": PID, "links": links}
    (dest / "links.yaml").write_text(yaml.safe_dump(links_doc), encoding="utf-8")
    return papers_root


def test_disease_view_attaches_recomputed_evidence_context_model_tests_and_renders(reg, views, tmp_path, capsys, monkeypatch):
    monkeypatch.setitem(dv_mod.PREREGISTERED_N_TESTS_BY_CONTRAST, SYNTH_CONTRAST, 3)
    claims = [
        _claim(
            f"{PID}.c01", "decrease", FAKE_G001, target=TSC1_MOUSE,
            quote="FAKE_G001 was one of the most significantly down-regulated transcripts.",
        ),
        _claim(
            f"{PID}.c02", "decrease", FAKE_G002, target=TSC1_MOUSE,
            quote="FAKE_G002 was downregulated.", qualifiers={"cell_population": "synthetic snRNA clusters"},
        ),
        _claim(
            f"{PID}.c03", "decrease", FAKE_G003, target=TSC1_MOUSE,
            quote="FAKE_G003 was downregulated.", qualifiers={"cell_population": "synthetic snRNA clusters"},
        ),
    ]
    links = [
        _link(f"{PID}.c01", FAKE_G001, link_status="proposed", link_type="same_experiment"),
        _link(f"{PID}.c02", FAKE_G002, link_status="proxy_only", link_type="same_paper_other_assay",
              context_match="sibling", modality_match="different"),
        _link(f"{PID}.c03", FAKE_G003, link_status="proxy_only", link_type="same_paper_other_assay",
              context_match="sibling", modality_match="different"),
    ]
    papers = _build_paper_dir(tmp_path, claims, links, disease_state=DISEASE, assay="EFO:0008913")
    df = _make_contrast_df(
        {
            FAKE_G001: {
                "m0_author": {"effect": -1.60, "std_error": 0.44, "p_value": 0.003912},
                "m1_replicate_adjusted": {"effect": -1.60, "std_error": 0.44, "p_value": 0.003912},
            },
            FAKE_G002: {
                "m0_author": {"effect": +2.15, "std_error": 0.26, "p_value": 0.0011},
                "m1_replicate_adjusted": {"effect": +2.15, "std_error": 0.26, "p_value": 0.0011},
            },
            FAKE_G003: {
                "m0_author": {"effect": +0.90, "std_error": 0.36, "p_value": 0.067},
                "m1_replicate_adjusted": {"effect": +0.90, "std_error": 0.36, "p_value": 0.067},
            },
        },
        n_bg=199,
        n_case=3,
        n_ref=3,
    )
    flags = [
        "biological_anomaly_review: synthetic marker note",
        f"design_flag[{SYNTH_CONTRAST}]: confounded_with_contrast (sex is 100% confounded with genotype; the genotype effect cannot be separated from a sex effect; effects are reported unadjusted) (sex was inferred from expression)",
        f"{SYNTH_CONTRAST}: totals_differ_between_arms, log2(mean column total case / reference) +0.722",
        f"design_flag[{SYNTH_OTHER_CONTRAST}]: low_n (should be filtered out)",
    ]
    vdir = _write_vectors(tmp_path, df, flags)

    # Backward compatibility when vectors_dir=None
    plain = disease_view(DISEASE, papers, views, layer="open_core", reg=reg)
    plain_tsc1 = next(g for g in plain["parts"]["genes_associated"]["rows"] if g["gene_id"] == TSC1)
    assert "recomputed_vectors_loaded" not in plain
    assert "gene_only_linked_claims" not in plain_tsc1
    assert all("recomputed_evidence" not in c for c in plain_tsc1["linked_claims"])

    v = disease_view(DISEASE, papers, views, layer="open_core", reg=reg, vectors_dir=vdir)
    assert v["recomputed_vectors_loaded"] is True
    assert v["n_recomputed_links"] == 3
    assert v["n_gene_only_claims"] == 0
    assert v["n_excluded_gene_only_claims"] == 0
    tsc1 = next(g for g in v["parts"]["genes_associated"]["rows"] if g["gene_id"] == TSC1)
    assert tsc1["gene_only_linked_claims"] == []
    assert tsc1["order_score"] is not None and tsc1["order_source"] is not None
    by_cid = {c["claim_id"]: c["recomputed_evidence"][0] for c in tsc1["linked_claims"]}
    expected_g1_verdict = "not recovered (direction matches, p 0.0039, two-sided pooled-variance t, df 4, n 3 vs 3)"
    expected_sex_caveat = "appears confounded with genotype (sex inferred from expression)"
    assert by_cid[f"{PID}.c01"]["agreement_label"] == expected_g1_verdict
    assert by_cid[f"{PID}.c02"]["agreement_label"] == "proxy: opposite direction"
    assert by_cid[f"{PID}.c03"]["agreement_label"] == "proxy: no support"
    for ev in by_cid.values():
        assert ev["low_power_note"] == "low-powered (n=3 vs 3)"
        assert ev["sex_caveat"] == expected_sex_caveat
        assert "not reported in deposit" not in ev["sex_caveat"]
        assert ev["alpha_source"] == "preregistered"
        assert any("confounded_with_contrast" in f for f in ev["receipt_flags"])
        assert all("100% confounded" not in f for f in ev["receipt_flags"])
        assert any("totals_differ_between_arms" in f for f in ev["receipt_flags"])
        assert not any(SYNTH_OTHER_CONTRAST in f for f in ev["receipt_flags"])

    text = render_disease_view(v)
    assert f"verdict: {expected_g1_verdict}" in text
    assert "verdict: agrees" not in text
    assert "verdict: proxy: opposite direction" in text
    assert "verdict: proxy: no support" in text
    assert "low-powered (n=3 vs 3)" in text
    assert "pre-registered alpha=0.01667 (0.05/3, two-sided pooled-variance t)" in text
    assert f"sex caveat: {expected_sex_caveat}" in text
    # Kill test_name_dropped_from_models mutant: verify test name appears directly on the models line!
    model_lines = [ln for ln in text.splitlines() if "models (log2FC):" in ln]
    assert len(model_lines) == 3
    for mline in model_lines:
        assert "m0=" in mline and "m1=" in mline and "two-sided pooled-variance t, df 4, n 3 vs 3)" in mline
    assert "single-cell RNA sequencing (EFO:0008913), animal_in_vivo" in text
    assert "[proxy: context_match=sibling, modality_match=different]" in text
    assert "100% confounded" not in text
    assert "confounded_with_contrast" in text
    assert "totals_differ_between_arms" in text
    assert "rank check: not recovered" in text
    assert "reproduc" not in text.lower()

    # CLI --vectors-dir smoke test (text and --json, no path leak)
    rc = main(["disease-view", DISEASE, "--papers-root", str(papers), "--views-dir", str(views), "--vectors-dir", str(vdir)])
    assert rc == 0
    cli_out = capsys.readouterr().out
    assert f"verdict: {expected_g1_verdict}" in cli_out and "verdict: proxy: opposite direction" in cli_out
    assert "100% confounded" not in cli_out
    assert str(vdir) not in cli_out

    rc = main(["disease-view", DISEASE, "--papers-root", str(papers), "--views-dir", str(views), "--vectors-dir", str(vdir), "--json"])
    assert rc == 0
    cli_json = capsys.readouterr().out
    assert str(vdir) not in cli_json
    assert json.loads(cli_json)["n_recomputed_links"] == 3


def test_missing_unreadable_or_malformed_receipt_fails_loudly_and_isolates_contrasts(reg, views, tmp_path):
    """Missing/unreadable receipt, non-dict info, non-string soft_flags/vector_files/notes MUST fail loudly.
    Also verifies another contrast's flag does not attach even when vector_files is omitted."""
    claims = [_claim(f"{PID}.c01", "decrease", FAKE_G001, target=TSC1_MOUSE)]
    links = [_link(f"{PID}.c01", FAKE_G001)]
    papers = _build_paper_dir(tmp_path / "p", claims, links, disease_state=DISEASE)
    df = _make_contrast_df(
        {FAKE_G001: {"m0_author": {"effect": -2.5, "p_value": 0.002}, "m1_replicate_adjusted": {"effect": -2.5, "p_value": 0.002}}},
    )

    vdir_missing = tmp_path / "vec_noreceipt"
    vdir_missing.mkdir()
    pq.write_table(pa.Table.from_pandas(df, preserve_index=False), vdir_missing / f"{SYNTH_CONTRAST}.parquet")
    with pytest.raises(FileNotFoundError, match="receipt.json"):
        disease_view(DISEASE, papers, views, layer="open_core", reg=reg, vectors_dir=vdir_missing)

    vdir_badjson = tmp_path / "vec_badjson"
    vdir_badjson.mkdir()
    pq.write_table(pa.Table.from_pandas(df, preserve_index=False), vdir_badjson / f"{SYNTH_CONTRAST}.parquet")
    (vdir_badjson / "receipt.json").write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError, match="receipt.json"):
        disease_view(DISEASE, papers, views, layer="open_core", reg=reg, vectors_dir=vdir_badjson)

    vdir_noflags = tmp_path / "vec_noflags"
    vdir_noflags.mkdir()
    pq.write_table(pa.Table.from_pandas(df, preserve_index=False), vdir_noflags / f"{SYNTH_CONTRAST}.parquet")
    (vdir_noflags / "receipt.json").write_text(json.dumps({"dataset_id": "GSE_SYNTH_140"}), encoding="utf-8")
    with pytest.raises(ValueError, match="soft_flags"):
        disease_view(DISEASE, papers, views, layer="open_core", reg=reg, vectors_dir=vdir_noflags)

    # Round 4 fail-loudly checks: info must be dict, soft_flags/vector_files elements must be str
    vdir_info_list = _write_vectors(tmp_path / "v_infolist", df, [], receipt_overrides={"info": ["not", "a", "dict"]})
    with pytest.raises(ValueError, match="'info' must be a JSON object"):
        disease_view(DISEASE, papers, views, layer="open_core", reg=reg, vectors_dir=vdir_info_list)

    vdir_bad_flag = _write_vectors(tmp_path / "v_badflag", df, [12345])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="soft_flags"):
        disease_view(DISEASE, papers, views, layer="open_core", reg=reg, vectors_dir=vdir_bad_flag)

    vdir_bad_vfiles = _write_vectors(tmp_path / "v_badvf", df, [], receipt_overrides={"vector_files": [123]})
    with pytest.raises(ValueError, match="vector_files"):
        disease_view(DISEASE, papers, views, layer="open_core", reg=reg, vectors_dir=vdir_bad_vfiles)

    # Non-string link notes or receipt_flags fails loudly in classify_recomputed_link
    with pytest.raises(ValueError, match="notes"):
        classify_recomputed_link(_claim("c1", "decrease", FAKE_G001), _link("c1", FAKE_G001, notes=123), df, [], 1, reg)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="receipt flag"):
        classify_recomputed_link(_claim("c1", "decrease", FAKE_G001), _link("c1", FAKE_G001), df, [123], 1, reg)  # type: ignore[list-item]

    # Multi-contrast isolation when vector_files is omitted from receipt.json
    other_flag = [
        f"design_flag[{SYNTH_OTHER_CONTRAST}]: confounded_with_contrast (sex is 100% confounded with treatment; effects are reported unadjusted)"
    ]
    vdir_novf = _write_vectors(tmp_path / "v_novf", df, other_flag, receipt_overrides={"vector_files": None})
    v_novf = disease_view(DISEASE, papers, views, layer="open_core", reg=reg, vectors_dir=vdir_novf)
    ev_novf = next(g for g in v_novf["parts"]["genes_associated"]["rows"] if g["gene_id"] == TSC1)["linked_claims"][0]["recomputed_evidence"][0]
    assert ev_novf["sex_caveat"] is None
    assert not any(SYNTH_OTHER_CONTRAST in f for f in ev_novf["receipt_flags"])


def test_preregistered_threshold_protection_and_honest_alpha_labels(reg, views, tmp_path, capsys, monkeypatch):
    """1. Pinned contrasts stay invariant to a 4th link AND refuse conflicting --preregistered-n-tests overrides.
    2. Real pinned contrast GSE229552.tsc2_mut_vs_wt_nsc refuses --preregistered-n-tests 50 loudly.
    3. Unpinned contrasts label caller-supplied counts as 'caller-specified' and dynamic counts as 'post-hoc'."""
    base_claims = [
        _claim(f"{PID}.c01", "decrease", FAKE_G001, target=TSC1_MOUSE),
        _claim(f"{PID}.c02", "decrease", FAKE_G002, target=TSC1_MOUSE),
        _claim(f"{PID}.c03", "decrease", FAKE_G003, target=TSC1_MOUSE),
    ]
    fourth_claim = _claim(f"{PID}.c04", "decrease", FAKE_G004, target=TSC1_MOUSE)
    # p=0.014 < 0.05/3 (0.01667) but > 0.05/4 (0.0125)
    df = _make_contrast_df(
        {
            FAKE_G001: {"m0_author": {"effect": -1.5, "p_value": 0.014}, "m1_replicate_adjusted": {"effect": -1.5, "p_value": 0.014}},
            FAKE_G002: {"m0_author": {"effect": +2.1, "p_value": 0.001}, "m1_replicate_adjusted": {"effect": +2.1, "p_value": 0.001}},
            FAKE_G003: {"m0_author": {"effect": +0.9, "p_value": 0.07}, "m1_replicate_adjusted": {"effect": +0.9, "p_value": 0.07}},
            FAKE_G004: {"m0_author": {"effect": -1.2, "p_value": 0.002}, "m1_replicate_adjusted": {"effect": -1.2, "p_value": 0.002}},
        },
    )
    vdir = _write_vectors(tmp_path / "v_synth", df, [])
    links3 = [_link(f"{PID}.c01", FAKE_G001), _link(f"{PID}.c02", FAKE_G002), _link(f"{PID}.c03", FAKE_G003)]
    links4 = links3 + [_link(f"{PID}.c04", FAKE_G004)]
    p3 = _build_paper_dir(tmp_path / "p3", base_claims, links3, disease_state=DISEASE)
    p4 = _build_paper_dir(tmp_path / "p4", base_claims + [fourth_claim], links4, disease_state=DISEASE)

    # A. Pinned synthetic contrast: invariant to 4th link, accepts matching 3, refuses conflicting 50
    monkeypatch.setitem(dv_mod.PREREGISTERED_N_TESTS_BY_CONTRAST, SYNTH_CONTRAST, 3)
    v3 = disease_view(DISEASE, p3, views, layer="open_core", reg=reg, vectors_dir=vdir)
    v4 = disease_view(DISEASE, p4, views, layer="open_core", reg=reg, vectors_dir=vdir)
    ev3 = next(g for g in v3["parts"]["genes_associated"]["rows"] if g["gene_id"] == TSC1)["linked_claims"][0]["recomputed_evidence"][0]
    ev4 = next(g for g in v4["parts"]["genes_associated"]["rows"] if g["gene_id"] == TSC1)["linked_claims"][0]["recomputed_evidence"][0]
    assert ev3["n_bonferroni_tests"] == 3 and ev4["n_bonferroni_tests"] == 3
    assert ev3["alpha_source"] == "preregistered" and ev4["alpha_source"] == "preregistered"
    assert ev3["agreement_label"] == "agrees" and ev4["agreement_label"] == "agrees"
    assert "pre-registered alpha=0.01667 (0.05/3, two-sided pooled-variance t)" in render_disease_view(v4)

    # Matching explicit count 3 succeeds
    v4_match = disease_view(DISEASE, p4, views, layer="open_core", reg=reg, vectors_dir=vdir, preregistered_n_tests=3)
    assert next(g for g in v4_match["parts"]["genes_associated"]["rows"] if g["gene_id"] == TSC1)["linked_claims"][0]["recomputed_evidence"][0]["alpha_source"] == "preregistered"

    # Conflicting override (int or dict) on pinned contrast MUST raise ValueError
    with pytest.raises(ValueError, match="pinned pre-registered test count 3"):
        disease_view(DISEASE, p3, views, layer="open_core", reg=reg, vectors_dir=vdir, preregistered_n_tests=50)
    with pytest.raises(ValueError, match="pinned pre-registered test count 3"):
        disease_view(DISEASE, p3, views, layer="open_core", reg=reg, vectors_dir=vdir, preregistered_n_tests={SYNTH_CONTRAST: 50})

    # B. Dedicated test on the REAL pinned GSE229552.tsc2_mut_vs_wt_nsc entry (fails before any numbers are read!)
    p_real_pin = _build_paper_dir(
        tmp_path / "p_real_pin",
        [_claim(f"{PID}.c01", "decrease", FAKE_G001, target=TSC1_MOUSE)],
        [_link(f"{PID}.c01", FAKE_G001, contrast_id=REAL_CONTRAST)],
        disease_state=DISEASE,
    )
    empty_vdir = tmp_path / "empty_vdir"
    empty_vdir.mkdir()
    with pytest.raises(ValueError, match="pinned pre-registered test count 3"):
        disease_view(DISEASE, p_real_pin, views, layer="open_core", reg=reg, vectors_dir=empty_vdir, preregistered_n_tests=50)
    with pytest.raises(ValueError, match="pinned pre-registered test count 3"):
        main([
            "disease-view", DISEASE, "--papers-root", str(p_real_pin), "--views-dir", str(views),
            "--vectors-dir", str(empty_vdir), "--preregistered-n-tests", "50",
        ])

    # C. Unpinned contrast: caller-supplied count is labeled 'caller-specified' (NEVER 'pre-registered')
    unpinned_cid = "GSE_SYNTH_140.unpinned_contrast"
    df_u = _make_contrast_df(
        {
            FAKE_G001: {"m0_author": {"effect": -1.5, "p_value": 0.014}, "m1_replicate_adjusted": {"effect": -1.5, "p_value": 0.014}},
            FAKE_G002: {"m0_author": {"effect": +2.1, "p_value": 0.001}, "m1_replicate_adjusted": {"effect": +2.1, "p_value": 0.001}},
            FAKE_G003: {"m0_author": {"effect": +0.9, "p_value": 0.07}, "m1_replicate_adjusted": {"effect": +0.9, "p_value": 0.07}},
            FAKE_G004: {"m0_author": {"effect": -1.2, "p_value": 0.002}, "m1_replicate_adjusted": {"effect": -1.2, "p_value": 0.002}},
        },
        contrast_id=unpinned_cid,
    )
    vdir_u = _write_vectors(tmp_path / "v_unpinned", df_u, [], contrast_id=unpinned_cid)
    ulinks4 = [
        _link(f"{PID}.c01", FAKE_G001, contrast_id=unpinned_cid),
        _link(f"{PID}.c02", FAKE_G002, contrast_id=unpinned_cid),
        _link(f"{PID}.c03", FAKE_G003, contrast_id=unpinned_cid),
        _link(f"{PID}.c04", FAKE_G004, contrast_id=unpinned_cid),
    ]
    pu4 = _build_paper_dir(tmp_path / "pu4", base_claims + [fourth_claim], ulinks4, disease_state=DISEASE)

    vu_caller = disease_view(
        DISEASE, pu4, views, layer="open_core", reg=reg, vectors_dir=vdir_u,
        preregistered_n_tests={unpinned_cid: 3},
    )
    evu_caller = next(g for g in vu_caller["parts"]["genes_associated"]["rows"] if g["gene_id"] == TSC1)["linked_claims"][0]["recomputed_evidence"][0]
    assert evu_caller["n_bonferroni_tests"] == 3
    assert evu_caller["alpha_source"] == "caller_specified"
    assert evu_caller["agreement_label"] == "agrees"
    rendered_caller = render_disease_view(vu_caller)
    assert "caller-specified alpha=0.01667 (0.05/3, two-sided pooled-variance t)" in rendered_caller
    assert "pre-registered alpha" not in rendered_caller

    # CLI integer --preregistered-n-tests on an unpinned contrast uses that integer AND labels it caller-specified
    capsys.readouterr()
    rc = main([
        "disease-view", DISEASE, "--papers-root", str(pu4), "--views-dir", str(views),
        "--vectors-dir", str(vdir_u), "--preregistered-n-tests", "10",
    ])
    assert rc == 0
    cli_caller = capsys.readouterr().out
    assert "caller-specified alpha=0.005 (0.05/10, two-sided pooled-variance t)" in cli_caller
    assert "pre-registered alpha" not in cli_caller

    # D. Unpinned contrast without caller override: dynamic link count is honestly labeled post-hoc
    vu_posthoc = disease_view(DISEASE, pu4, views, layer="open_core", reg=reg, vectors_dir=vdir_u)
    evu_ph = next(g for g in vu_posthoc["parts"]["genes_associated"]["rows"] if g["gene_id"] == TSC1)["linked_claims"][0]["recomputed_evidence"][0]
    assert evu_ph["n_bonferroni_tests"] == 4
    assert evu_ph["alpha_source"] == "link_count"
    assert evu_ph["agreement_label"] == "same direction, not distinguishable from zero at this sample size"
    rendered_ph = render_disease_view(vu_posthoc)
    assert "alpha=0.0125 (0.05/4, post-hoc over 4 linked claims, two-sided pooled-variance t)" in rendered_ph
    assert "pre-registered alpha" not in rendered_ph


def test_load_entries_validates_links_schema_and_paper_id(tmp_path):
    bad_schema_papers = _build_paper_dir(
        tmp_path / "bad_schema",
        [_claim(f"{PID}.c01", "decrease", FAKE_G001, target="UNRESOLVED:FAKE_TARGET")],
        [_link(f"{PID}.c01", FAKE_G001, link_status="not_a_valid_status")],
        disease_state=None,
    )
    with pytest.raises(ValueError, match="does not match links.schema.json"):
        dv_mod.load_entries(bad_schema_papers)

    bad_pid_papers = _build_paper_dir(
        tmp_path / "bad_pid",
        [_claim(f"{PID}.c01", "decrease", FAKE_G001, target="UNRESOLVED:FAKE_TARGET")],
        [_link(f"{PID}.c01", FAKE_G001)],
        disease_state=None,
    )
    links_path = bad_pid_papers / PID / "links.yaml"
    links_doc = yaml.safe_load(links_path.read_text(encoding="utf-8"))
    links_doc["paper_id"] = "DOI_FAKE_OTHER"
    links_path.write_text(yaml.safe_dump(links_doc), encoding="utf-8")
    with pytest.raises(ValueError, match="differs from paper.yaml"):
        dv_mod.load_entries(bad_pid_papers)


def test_gene_only_recomputed_claims_do_not_pollute_strict_links_and_ignore_other_disease(reg, views, tmp_path):
    claims = [_claim(f"{PID}.c01", "decrease", FAKE_G001, target=TSC1_MOUSE)]
    links = [_link(f"{PID}.c01", FAKE_G001)]
    df = _make_contrast_df(
        {FAKE_G001: {"m0_author": {"effect": -2.5, "p_value": 0.002}, "m1_replicate_adjusted": {"effect": -2.5, "p_value": 0.002}}},
    )
    vdir = _write_vectors(tmp_path, df, [])

    papers_none = _build_paper_dir(tmp_path / "none_ds", claims, links, disease_state=None)
    v_none = disease_view(DISEASE, papers_none, views, layer="open_core", reg=reg, vectors_dir=vdir)
    assert v_none["links"] == []
    assert v_none["n_claims_recording_disease"] == 0 and v_none["n_claims_linked"] == 0
    assert v_none["n_gene_only_claims"] == 1
    assert v_none["n_excluded_gene_only_claims"] == 0
    assert v_none["parts"]["tissues_affected"]["rows"] == []
    assert v_none["parts"]["genes_regulating"]["rows"] == []
    tsc1 = next(g for g in v_none["parts"]["genes_associated"]["rows"] if g["gene_id"] == TSC1)
    assert tsc1["linked_claims"] == []
    assert len(tsc1["gene_only_linked_claims"]) == 1
    assert tsc1["gene_only_linked_claims"][0]["disease_link"] == "gene_only_weaker"
    assert tsc1["gene_only_linked_claims"][0]["claim_type"] == "quantitative_result"
    assert tsc1["gene_only_linked_claims"][0]["recomputed_evidence"][0]["agreement_label"] == "agrees"
    rendered = render_disease_view(v_none)
    assert "Gene-only weaker-grade claims (gene_only_weaker) attached under curated-genetic disease genes: 1 (no disease recorded on context)." in rendered
    assert "[claims: 0 exact, 1 gene_only_weaker]" in rendered
    assert "gene_only_weaker (no disease recorded on context)" in rendered
    assert "verdict: agrees" in rendered

    papers_other = _build_paper_dir(tmp_path / "other_ds", claims, links, disease_state=OTHER_DISEASE)
    v_other = disease_view(DISEASE, papers_other, views, layer="open_core", reg=reg, vectors_dir=vdir)
    tsc1_other = next(g for g in v_other["parts"]["genes_associated"]["rows"] if g["gene_id"] == TSC1)
    assert tsc1_other["linked_claims"] == [] and tsc1_other["gene_only_linked_claims"] == []
    assert v_other["n_gene_only_claims"] == 0 and v_other["n_recomputed_links"] == 0


def test_gene_only_layer_propagation_curated_only_sources_and_guard(reg, views, tmp_path, monkeypatch):
    """Kills gene_only_layer_const, gene_only_guard_removed, r3_gene_only_sources_all_edges,
    and r3_gene_only_layers_all_edges."""
    df = _make_contrast_df(
        {FAKE_G001: {"m0_author": {"effect": -2.5, "p_value": 0.002}, "m1_replicate_adjusted": {"effect": -2.5, "p_value": 0.002}}},
    )
    vdir = _write_vectors(tmp_path / "vec", df, [])
    links = [_link(f"{PID}.c01", FAKE_G001)]
    papers_tsc1 = _build_paper_dir(tmp_path / "tsc1_none", [_claim(f"{PID}.c01", "decrease", FAKE_G001, target=TSC1_MOUSE)], links, disease_state=None)

    # Under 'combined', TSC1 has curated genetic edges in open_core, restricted, and unreviewed.
    v_comb = disease_view(DISEASE, papers_tsc1, views, layer="combined", reg=reg, vectors_dir=vdir)
    tsc1_comb = next(g for g in v_comb["parts"]["genes_associated"]["rows"] if g["gene_id"] == TSC1)
    expected_layers = sorted(
        {strictest([CLAIM_LAYER, e["licence_layer"]]) for e in tsc1_comb["edges"] if e["source"] in CURATED_GENETIC_SOURCES},
        key=LAYERS.index,
    )
    assert {"open_core", "restricted", "unreviewed"} <= set(expected_layers)
    assert tsc1_comb["gene_only_linked_claims"][0]["licence_layers"] == expected_layers

    # Under 'combined', VHL has curated 'eva' (open_core) PLUS non-curated 'europepmc'/'open_targets' (unreviewed):
    # sources and licence_layers MUST come ONLY from curated edges (kills r3_gene_only_sources_all_edges & r3_gene_only_layers_all_edges)!
    papers_vhl = _build_paper_dir(tmp_path / "vhl_none", [_claim(f"{PID}.c01", "decrease", FAKE_G001, target=VHL)], links, disease_state=None)
    v_vhl_comb = disease_view(DISEASE, papers_vhl, views, layer="combined", reg=reg, vectors_dir=vdir)
    vhl_comb = next(g for g in v_vhl_comb["parts"]["genes_associated"]["rows"] if g["gene_id"] == VHL)
    assert any(e["licence_layer"] == "unreviewed" for e in vhl_comb["edges"])
    assert vhl_comb["gene_only_linked_claims"][0]["sources"] == ["eva"]
    assert vhl_comb["gene_only_linked_claims"][0]["licence_layers"] == ["open_core"]

    # Restricted and unreviewed views propagate their exact layer (not open_core)
    v_rest = disease_view(DISEASE, papers_tsc1, views, layer="restricted", reg=reg, vectors_dir=vdir)
    assert next(g for g in v_rest["parts"]["genes_associated"]["rows"] if g["gene_id"] == TSC1)["gene_only_linked_claims"][0]["licence_layers"] == ["restricted"]
    v_unrev = disease_view(DISEASE, papers_tsc1, views, layer="unreviewed", reg=reg, vectors_dir=vdir)
    assert next(g for g in v_unrev["parts"]["genes_associated"]["rows"] if g["gene_id"] == TSC1)["gene_only_linked_claims"][0]["licence_layers"] == ["unreviewed"]

    # Runtime gene_only layer guard: when CLAIM_LAYER is stricter than view_layers, q['genes'] passes the
    # KAN-147 top-level guard and the gene_only RuntimeError guard MUST catch it (kills gene_only_guard_removed!).
    monkeypatch.setattr(dv_mod, "CLAIM_LAYER", "restricted")
    with pytest.raises(RuntimeError, match="outside view"):
        disease_view(DISEASE, papers_tsc1, views, layer="open_core", reg=reg, vectors_dir=vdir)


@pytest.mark.parametrize(
    "curated_source",
    ["clingen", "eva", "gene2phenotype", "genomics_england", "orphanet", "uniprot_literature", "uniprot_variants"],
)
def test_every_curated_genetic_source_individually_qualifies_gene_only(reg, views, tmp_path, monkeypatch, curated_source):
    """Tests each of the 7 CURATED_GENETIC_SOURCES as the sole edge on a gene (kills all 7 r3_allow_drop_* mutants)."""
    df = _make_contrast_df(
        {FAKE_G001: {"m0_author": {"effect": -2.5, "p_value": 0.002}, "m1_replicate_adjusted": {"effect": -2.5, "p_value": 0.002}}},
    )
    vdir = _write_vectors(tmp_path / "vec", df, [])
    papers = _build_paper_dir(
        tmp_path / "p", [_claim(f"{PID}.c01", "decrease", FAKE_G001, target=VHL)], [_link(f"{PID}.c01", FAKE_G001)], disease_state=None
    )
    real_dq = dv_mod.disease_query

    def single_source_query(v_dir, d_id, layer="open_core"):
        res = copy.deepcopy(real_dq(v_dir, d_id, layer=layer))
        for g in res["genes"]:
            if g["gene_id"] == VHL:
                g["edges"] = [{**g["edges"][0], "source": curated_source, "licence_layer": "open_core"}]
        return res

    monkeypatch.setattr(dv_mod, "disease_query", single_source_query)
    v = disease_view(DISEASE, papers, views, layer="open_core", reg=reg, vectors_dir=vdir)
    assert v["n_gene_only_claims"] == 1
    assert v["n_excluded_gene_only_claims"] == 0
    assert v["excluded_gene_only_claims"] == []
    vhl_row = next(g for g in v["parts"]["genes_associated"]["rows"] if g["gene_id"] == VHL)
    assert vhl_row["gene_only_linked_claims"][0]["sources"] == [curated_source]


@pytest.mark.parametrize("non_curated_source", ["impc", "europepmc", "eva_somatic", "open_targets", "clinical_precedence"])
def test_non_curated_sources_excluded_counted_and_named(reg, views, tmp_path, monkeypatch, non_curated_source):
    """Kills all 5 r3_allow_add_* mutants AND verifies Item 2: excluded gene-only claims are counted and named."""
    df = _make_contrast_df(
        {FAKE_G001: {"m0_author": {"effect": -2.5, "p_value": 0.002}, "m1_replicate_adjusted": {"effect": -2.5, "p_value": 0.002}}},
    )
    vdir = _write_vectors(tmp_path / "vec", df, [])
    papers = _build_paper_dir(
        tmp_path / "p", [_claim(f"{PID}.c01", "decrease", FAKE_G001, target=VHL)], [_link(f"{PID}.c01", FAKE_G001)], disease_state=None
    )
    real_dq = dv_mod.disease_query

    def single_non_curated_query(v_dir, d_id, layer="open_core"):
        res = copy.deepcopy(real_dq(v_dir, d_id, layer=layer))
        for g in res["genes"]:
            if g["gene_id"] == VHL:
                g["edges"] = [{**g["edges"][0], "source": non_curated_source, "licence_layer": "open_core"}]
        return res

    monkeypatch.setattr(dv_mod, "disease_query", single_non_curated_query)
    v = disease_view(DISEASE, papers, views, layer="open_core", reg=reg, vectors_dir=vdir)
    assert v["n_gene_only_claims"] == 0
    assert v["n_excluded_gene_only_claims"] == 1
    assert v["excluded_gene_only_claims"] == [{
        "claim_id": f"{PID}.c01",
        "paper_id": PID,
        "gene_id": VHL,
        "symbol": "SYNTH_GENE_E",
        "sources": [non_curated_source],
        "reason": "no curated genetic source in view",
    }]
    rendered = render_disease_view(v)
    assert "Excluded by curated-genetic rule: 1." in rendered
    assert "Gene-only claims excluded by curated-genetic rule: 1" in rendered
    assert f"{PID}.c01 on SYNTH_GENE_E ({VHL}) [sources: {non_curated_source}]: no curated genetic source in view" in rendered


def test_gene_only_real_fixture_layer_specificity_and_exclusions(reg, views, tmp_path):
    """Real Open Targets fixture check across layers: PTGS2 (impc), MTOR (europepmc), FKBP1A (drugs/europepmc),
    and VHL (eva in open_core, europepmc only in unreviewed)."""
    df = _make_contrast_df(
        {FAKE_G001: {"m0_author": {"effect": -2.5, "p_value": 0.002}, "m1_replicate_adjusted": {"effect": -2.5, "p_value": 0.002}}},
    )
    vdir = _write_vectors(tmp_path / "vec", df, [])
    links = [_link(f"{PID}.c01", FAKE_G001)]

    # VHL in unreviewed has only europepmc -> excluded and named
    papers_vhl = _build_paper_dir(tmp_path / "vhl", [_claim(f"{PID}.c01", "decrease", FAKE_G001, target=VHL)], links, disease_state=None)
    v_vhl_unrev = disease_view(DISEASE, papers_vhl, views, layer="unreviewed", reg=reg, vectors_dir=vdir)
    assert v_vhl_unrev["n_gene_only_claims"] == 0 and v_vhl_unrev["n_excluded_gene_only_claims"] == 1

    # PTGS2 (impc in open_core; impc+clinical_precedence+europepmc in combined) -> excluded and named
    papers_ptgs2 = _build_paper_dir(tmp_path / "ptgs2", [_claim(f"{PID}.c01", "decrease", FAKE_G001, target=PTGS2)], links, disease_state=None)
    for layer_name in ("open_core", "combined"):
        v_ptgs2 = disease_view(DISEASE, papers_ptgs2, views, layer=layer_name, reg=reg, vectors_dir=vdir)
        assert v_ptgs2["n_gene_only_claims"] == 0 and v_ptgs2["n_excluded_gene_only_claims"] == 1

    # MTOR (europepmc in combined) and FKBP1A (clinical_precedence + europepmc in combined) -> excluded and named
    for name, target in (("mtor", MTOR_MOUSE), ("fkbp", FKBP1A)):
        papers_t = _build_paper_dir(tmp_path / name, [_claim(f"{PID}.c01", "decrease", FAKE_G001, target=target)], links, disease_state=None)
        v_t = disease_view(DISEASE, papers_t, views, layer="combined", reg=reg, vectors_dir=vdir)
        assert v_t["n_gene_only_claims"] == 0 and v_t["n_excluded_gene_only_claims"] == 1


def test_sex_caveat_reported_inferred_covariate_left_out_and_edge_cases(reg, views, tmp_path):
    """Covers Item 5, 6, 7 sex-caveat rules:
    - Reported sex keeps '100% confounded' intact; preserves '1 of 8 left out' when unknown samples exist.
    - Inferred sex softens BOTH confounded_with_contrast AND batch_collinear(sex) consistently while leaving
      batch_collinear(batch) intact, and never says 'not reported in deposit'.
    - Multi-word group columns ('treatment arm') are preserved without truncation.
    - Contrast ID containing 'sex' (essex_vs_kent) on a batch flag does NOT trigger a sex caveat.
    - Unrecognized sex confound flag text is preserved instead of fabricating 'genotype'."""
    cid = "GSE_SYNTH_140.sex_study"
    claims = [_claim(f"{PID}.c01", "decrease", FAKE_G001, target=TSC1_MOUSE)]
    links = [_link(f"{PID}.c01", FAKE_G001, contrast_id=cid)]
    papers = _build_paper_dir(tmp_path / "p_sex", claims, links, disease_state=DISEASE)
    df = _make_contrast_df(
        {FAKE_G001: {"m0_author": {"effect": -2.5, "p_value": 0.002}, "m1_replicate_adjusted": {"effect": -2.5, "p_value": 0.002}}},
        contrast_id=cid,
    )

    # 1. Reported sex (no unknown samples): keep "100% confounded" intact
    reported_flags = [
        f"design_flag[{cid}]: confounded_with_contrast (sex is 100% confounded with treatment; the treatment effect cannot be separated from a sex effect; effects are reported unadjusted)",
    ]
    vdir_rep = _write_vectors(tmp_path / "v_rep", df, reported_flags, contrast_id=cid)
    v_rep = disease_view(DISEASE, papers, views, layer="open_core", reg=reg, vectors_dir=vdir_rep)
    ev_rep = next(g for g in v_rep["parts"]["genes_associated"]["rows"] if g["gene_id"] == TSC1)["linked_claims"][0]["recomputed_evidence"][0]
    assert ev_rep["sex_caveat"] == "100% confounded with treatment"
    assert any("sex is 100% confounded with treatment" in f for f in ev_rep["receipt_flags"])
    assert "appears confounded" not in render_disease_view(v_rep)

    # 2. Reported sex with unknown samples left out: preserve "1 of 8 left out" in caveat
    left_out_flags = [
        f"design_flag[{cid}]: confounded_with_contrast (sex is 100% confounded with treatment; the treatment effect cannot be separated from a sex effect; effects are reported unadjusted; 1 of 8 case and reference samples have no known sex and were left out)",
    ]
    caveat_lo, sanitized_lo = _sex_caveat_and_sanitized_flags(left_out_flags)
    assert caveat_lo == "100% confounded with treatment (1 of 8 left out)"
    assert "sex is 100% confounded with treatment" in sanitized_lo[0]

    # 3. Inferred sex + sex also declared as a covariate + batch covariate:
    #    soften BOTH sex flags consistently, keep batch 100% intact, no 'not reported in deposit'
    inferred_cov_flags = [
        f"design_flag[{cid}]: batch_collinear (batch is 100% confounded with treatment; m1/m2 covariates not_estimable)",
        f"design_flag[{cid}]: batch_collinear (sex is 100% confounded with treatment; m1/m2 covariates not_estimable)",
        f"design_flag[{cid}]: confounded_with_contrast (sex is 100% confounded with treatment; the treatment effect cannot be separated from a sex effect; effects are reported unadjusted) (Sex Was Inferred From Expression)",
    ]
    vdir_inf = _write_vectors(tmp_path / "v_inf", df, inferred_cov_flags, contrast_id=cid)
    v_inf = disease_view(DISEASE, papers, views, layer="open_core", reg=reg, vectors_dir=vdir_inf)
    ev_inf = next(g for g in v_inf["parts"]["genes_associated"]["rows"] if g["gene_id"] == TSC1)["linked_claims"][0]["recomputed_evidence"][0]
    assert ev_inf["sex_caveat"] == "appears confounded with treatment (sex inferred from expression)"
    assert "not reported in deposit" not in ev_inf["sex_caveat"]
    assert any("batch is 100% confounded with treatment" in f for f in ev_inf["receipt_flags"])
    assert any("batch_collinear (sex appears confounded with treatment" in f for f in ev_inf["receipt_flags"])
    assert any("confounded_with_contrast (sex appears confounded with treatment" in f for f in ev_inf["receipt_flags"])
    assert not any("sex is 100% confounded" in f for f in ev_inf["receipt_flags"])

    # 4. Multi-word group column ("treatment arm") preserved intact
    space_flag = [
        f"design_flag[{cid}]: confounded_with_contrast (sex is 100% confounded with treatment arm; the treatment arm effect cannot be separated from a sex effect; effects are reported unadjusted)",
    ]
    assert _sex_caveat_and_sanitized_flags(space_flag)[0] == "100% confounded with treatment arm"

    # 5. Contrast ID containing 'sex' on a batch flag must NOT match as a sex confound
    essex_flag = ["design_flag[GSE_SYNTH_140.essex_vs_kent]: confounded_with_contrast (batch is 100% confounded with site)"]
    assert _sex_caveat_and_sanitized_flags(essex_flag)[0] is None

    # 6. Unrecognized sex confound wording preserves exact flag text instead of fabricating 'genotype'
    unusual_flag = [f"design_flag[{cid}]: confounded_with_contrast (sex completely confounded)"]
    cav_unusual, _ = _sex_caveat_and_sanitized_flags(unusual_flag)
    assert cav_unusual == "sex completely confounded"
    assert "genotype" not in cav_unusual


def test_missing_vectors_dir_fails_loudly(reg, views, tmp_path):
    with pytest.raises(FileNotFoundError, match="vectors_dir"):
        disease_view(DISEASE, KAN129_PAPERS, views, layer="open_core", reg=reg, vectors_dir=tmp_path / "missing")


# 3. Real GSE229552 adapter static check, sex inference unit check, and PMC10724693 links.yaml validation


def test_gse229552_static_only_check_and_manifest_fields():
    ds_dir = REPO_ROOT / "datasets" / "GSE229552"
    res, tables = check_dataset_dir(ds_dir, static_only=True)
    assert res.passed, res.hard_errors
    assert res.hard_errors == []
    assert tables is None
    assert any("source_sha256[GSE229552_NSC_bulk_transcriptome.xlsx]" in nr for nr in res.not_run)
    assert any("adapter_execution" in nr for nr in res.not_run)

    manifest = yaml.safe_load((ds_dir / "manifest.yaml").read_text(encoding="utf-8"))
    assert manifest["declared_scale"] == "normalized_counts"
    assert manifest["replicate_unit_evidence"] in {"paper_text", "repository_metadata"}
    assert manifest["sex_evidence"] == "inferred_from_expression"

    dropped_tsv = REPO_ROOT / "docs" / "trial_tuberous_sclerosis" / "gse229552_dropped_features.tsv"
    assert dropped_tsv.is_file()
    dropped_df = pd.read_csv(dropped_tsv, sep="\t")
    assert len(dropped_df) == 495
    assert dropped_df["reason"].value_counts().to_dict() == {
        "unmapped_symbol": 311,
        "shared_feature_id": 158,
        "gene_cell_not_text": 26,
    }


def test_gse229552_infer_sex_deterministic(monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location("gse229552_parse", REPO_ROOT / "datasets" / "GSE229552" / "parse.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    fake_markers = ("FAKE_Y1", "FAKE_Y2", "FAKE_Y3", "FAKE_Y4")
    monkeypatch.setattr(mod, "Y_SEX_MARKERS", fake_markers)
    mat = pd.DataFrame(
        {
            "SYNTH_M1": [800.0, 900.0, 950.0, 400.0],
            "SYNTH_F1": [5.0, 10.0, 20.0, 2.0],
            "SYNTH_AMB1": [500.0, 10.0, 500.0, 5.0],
        },
        index=list(fake_markers),
    )
    assert mod._infer_sex(mat, ["SYNTH_M1", "SYNTH_F1", "SYNTH_AMB1"]) == ["male", "female", "ambiguous"]

    with pytest.raises(ValueError, match="Missing Y-linked sex markers"):
        mod._infer_sex(mat.iloc[:-1], ["SYNTH_M1"])


def test_checker_link_modality_cell_type_and_model_system_rules_isolated(tmp_path):
    """Isolated synthetic tests (fake IDs only) exercising each link consistency rule in checker.py on its own."""
    fake_root = tmp_path / "fake_repo"
    fake_root.mkdir()
    (fake_root / "registry").symlink_to((REPO_ROOT / "registry").resolve())
    (fake_root / "schema").symlink_to((REPO_ROOT / "schema").resolve())

    fake_pid = "DOI_FAKE_140"
    fake_ds = "GSE_SYNTH_140"
    fake_cid = f"{fake_ds}.knockout_vs_ctrl"
    quote = "Synthetic target knockout decreased fake readout in synthetic cells."

    tdir = fake_root / "trusted_corpus"
    tdir.mkdir()
    (tdir / f"{fake_pid}.txt").write_text(quote + "\n", encoding="utf-8")

    pdir = fake_root / "papers" / fake_pid
    pdir.mkdir(parents=True)
    ds_dir = fake_root / "datasets" / fake_ds
    (ds_dir / "contrasts").mkdir(parents=True)

    (pdir / "paper.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "registry_version": "v1",
                "paper_id": fake_pid,
                "pmid": None,
                "pmcid": None,
                "doi": None,
                "title": "Synthetic link checker validation fixture",
                "year": 2026,
                "journal": "Synthetic Test Journal",
                "access_status": "open_access_reuse",
                "license": "CC-BY-4.0",
                "retracted": False,
                "provenance": {"contributor": "test_fixture", "agent": "a4b", "model": "hand-written"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (pdir / "claims.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "paper_id": fake_pid,
                "claims": [
                    {
                        "claim_id": f"{fake_pid}.c01",
                        "subject": {"type": "perturbation", "kind": "knockout", "target": "UNRESOLVED:FAKE_TARGET"},
                        "predicate": "decreases",
                        "object": {"type": "gene", "id": "UNRESOLVED:FAKE_G001"},
                        "direction": "decrease",
                        "magnitude": None,
                        "context_id": "ctx_synth",
                        "qualifiers": {},
                        "claim_type": "quantitative_result",
                        "asserted_strength": "causal",
                        "author_certainty": "demonstrated",
                        "backed_by": [f"{fake_pid}.e01"],
                        "reported_stats": None,
                        "locator": {"section": "Results", "figure_or_table": "Figure 1", "quote": quote},
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    def run_case(
        *,
        claim_assay: str = "UNRESOLVED:FAKE_ASSAY_A",
        ds_modality: str = "UNRESOLVED:FAKE_ASSAY_A",
        claim_cell: str | None = None,
        contrast_cell: str | None = None,
        claim_ms: str = "animal_in_vivo",
        contrast_ms: str = "animal_in_vivo",
        link_status: str = "proposed",
        link_type: str = "same_experiment",
        context_match: str = "exact",
        modality_match: str = "same",
    ):
        (pdir / "experiments.yaml").write_text(
            yaml.safe_dump(
                {
                    "schema_version": "0.1",
                    "paper_id": fake_pid,
                    "contexts": [
                        {
                            "context_id": "ctx_synth",
                            "taxon": "UNRESOLVED:FAKE_TAXON",
                            "anatomy": "UNRESOLVED:FAKE_ANATOMY",
                            "cell_type": claim_cell,
                            "model_system": claim_ms,
                            "sex": "mixed",
                            "age_or_stage": "adult",
                            "disease_state": None,
                        }
                    ],
                    "experiments": [
                        {
                            "experiment_id": f"{fake_pid}.e01",
                            "locator": "Figure 1",
                            "assay": claim_assay,
                            "design": "controlled_laboratory_experiment",
                            "context_id": "ctx_synth",
                            "variable": {"kind": "knockout", "target": "UNRESOLVED:FAKE_TARGET"},
                            "reported_n": 6,
                            "reported_unit": "independent_culture",
                            "data_availability": {"kind": "not_deposited", "accession_or_file": None},
                        }
                    ],
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        (ds_dir / "manifest.yaml").write_text(
            yaml.safe_dump(
                {
                    "schema_version": "0.1",
                    "registry_version": "v1",
                    "dataset_id": fake_ds,
                    "taxon": "UNRESOLVED:FAKE_TAXON",
                    "modality": ds_modality,
                    "declared_scale": "raw_counts",
                    "unit_of_replication": "independent_culture",
                    "replicate_unit_evidence": "paper_text",
                    "sources": [{"local_name": "synth.tsv", "sha256": "0" * 64, "bytes": 10}],
                    "parser": {"entrypoint": "parse.py:load_dataset"},
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        (ds_dir / "contrasts" / "knockout_vs_ctrl.yaml").write_text(
            yaml.safe_dump(
                {
                    "schema_version": "0.1",
                    "contrast_id": fake_cid,
                    "dataset_id": fake_ds,
                    "question_title": "Synthetic link check contrast",
                    "variable": {"kind": "knockout", "target": "UNRESOLVED:FAKE_TARGET"},
                    "variable_type": "two_group",
                    "group_column": "group",
                    "case_value": "ko",
                    "reference_value": "wt",
                    "unit_of_replication": "independent_culture",
                    "context": {
                        "taxon": "UNRESOLVED:FAKE_TAXON",
                        "anatomy": "UNRESOLVED:FAKE_ANATOMY",
                        "cell_type": contrast_cell,
                        "model_system": contrast_ms,
                        "sex": "mixed",
                        "age_or_stage": "adult",
                    },
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        (pdir / "links.yaml").write_text(
            yaml.safe_dump(
                {
                    "schema_version": "0.1",
                    "paper_id": fake_pid,
                    "links": [
                        {
                            "claim_id": f"{fake_pid}.c01",
                            "contrast_id": fake_cid,
                            "link_status": link_status,
                            "link_type": link_type,
                            "variable_match": "exact",
                            "context_match": context_match,
                            "modality_match": modality_match,
                            "feature_id": "UNRESOLVED:FAKE_G001",
                            "notes": None,
                        }
                    ],
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        return check_paper_dir(pdir, repo_root=fake_root, trusted_text_dir=tdir)

    # Valid direct link and valid proxy link pass cleanly
    ok_direct = run_case()
    assert ok_direct.passed, ok_direct.hard_errors
    ok_proxy = run_case(
        ds_modality="UNRESOLVED:FAKE_ASSAY_B",
        contrast_cell="UNRESOLVED:FAKE_CELL_TYPE",
        contrast_ms="animal_primary_ex_vivo",
        link_status="proxy_only",
        link_type="same_paper_other_assay",
        context_match="sibling",
        modality_match="different",
    )
    assert ok_proxy.passed, ok_proxy.hard_errors

    # 1. Cross-modality link cannot claim link_type='same_experiment' (even when modality_match='different' and proxy_only)
    r_cm_same_exp = run_case(
        ds_modality="UNRESOLVED:FAKE_ASSAY_B",
        modality_match="different",
        link_status="proxy_only",
        link_type="same_experiment",
    )
    assert not r_cm_same_exp.passed
    assert len(r_cm_same_exp.hard_errors) == 1
    assert "claims link_type='same_experiment', but claim assay" in r_cm_same_exp.hard_errors[0]

    # 2. Cross-modality link cannot use non-proxy status (even when modality_match='different' and same_paper_other_assay)
    r_cm_status = run_case(
        ds_modality="UNRESOLVED:FAKE_ASSAY_B",
        modality_match="different",
        link_type="same_paper_other_assay",
        link_status="proposed",
    )
    assert not r_cm_status.passed
    assert len(r_cm_status.hard_errors) == 1
    assert "Cross-modality link" in r_cm_status.hard_errors[0]

    # 3. Cell-type mismatch when ONLY contrast has a cell_type (claim cell_type is None)
    r_cell_exact = run_case(
        claim_cell=None,
        contrast_cell="UNRESOLVED:FAKE_CELL_TYPE",
        context_match="exact",
        link_status="proxy_only",
    )
    assert not r_cell_exact.passed
    assert len(r_cell_exact.hard_errors) == 1
    assert "claims context_match='exact', but claim cell_type='None'" in r_cell_exact.hard_errors[0]

    r_cell_status = run_case(
        claim_cell=None,
        contrast_cell="UNRESOLVED:FAKE_CELL_TYPE",
        context_match="parent_anatomy_or_bulk",
        link_status="proposed",
    )
    assert not r_cell_status.passed
    assert len(r_cell_status.hard_errors) == 1
    assert "mismatches cell_type ('None' vs 'UNRESOLVED:FAKE_CELL_TYPE')" in r_cell_status.hard_errors[0]

    # 4. model_system mismatch cannot claim context_match='exact' (isolated from link_type and link_status)
    r_ms_exact = run_case(
        claim_ms="animal_in_vivo",
        contrast_ms="animal_primary_ex_vivo",
        link_status="proxy_only",
        link_type="same_paper_other_assay",
        context_match="exact",
    )
    assert not r_ms_exact.passed
    assert len(r_ms_exact.hard_errors) == 1
    assert "claims context_match='exact', but claim model_system" in r_ms_exact.hard_errors[0]

    # 5. model_system mismatch cannot claim link_type='same_experiment' (isolated from context_match and link_status)
    r_ms_same_exp = run_case(
        claim_ms="animal_in_vivo",
        contrast_ms="animal_primary_ex_vivo",
        link_status="proxy_only",
        context_match="sibling",
        link_type="same_experiment",
    )
    assert not r_ms_same_exp.passed
    assert len(r_ms_same_exp.hard_errors) == 1
    assert "claims link_type='same_experiment', but claim model_system" in r_ms_same_exp.hard_errors[0]

    # 6. model_system mismatch cannot use non-proxy status (isolated from context_match and link_type)
    r_ms_status = run_case(
        claim_ms="animal_in_vivo",
        contrast_ms="animal_primary_ex_vivo",
        context_match="sibling",
        link_type="same_paper_other_assay",
        link_status="proposed",
    )
    assert not r_ms_status.passed
    assert len(r_ms_status.hard_errors) == 1
    assert "mismatches model_system" in r_ms_status.hard_errors[0]


def test_pmc10724693_links_yaml_schema_and_cross_checks(tmp_path, reg):
    pdir = REPO_ROOT / "papers" / "PMC1072" / "PMC10724693"
    links_doc = yaml.safe_load((pdir / "links.yaml").read_text(encoding="utf-8"))
    assert validate_v02(links_doc, "links", REPO_ROOT) == []
    assert validate_v02_entry(pdir, REPO_ROOT, reg=reg) == []
    by_claim = {lk["claim_id"]: lk for lk in links_doc["links"]}
    assert set(by_claim) == {"PMC10724693.c10", "PMC10724693.c11", "PMC10724693.c12"}

    assert by_claim["PMC10724693.c12"]["link_status"] == "proposed"
    assert by_claim["PMC10724693.c12"]["link_type"] == "same_experiment"
    assert by_claim["PMC10724693.c12"]["variable_match"] == "exact"
    assert by_claim["PMC10724693.c12"]["context_match"] == "exact"
    assert by_claim["PMC10724693.c12"]["modality_match"] == "same"
    assert by_claim["PMC10724693.c12"]["feature_id"] == REAL_SPARCL1

    for cid, fid in (("PMC10724693.c10", REAL_ALDOC), ("PMC10724693.c11", REAL_CKB)):
        assert by_claim[cid]["link_status"] == "proxy_only"
        assert by_claim[cid]["link_type"] == "same_paper_other_assay"
        assert by_claim[cid]["variable_match"] == "exact"
        assert by_claim[cid]["context_match"] == "sibling"
        assert by_claim[cid]["modality_match"] == "different"
        assert by_claim[cid]["feature_id"] == fid
    assert all(lk["contrast_id"] == REAL_CONTRAST for lk in links_doc["links"])

    claims_doc = yaml.safe_load((pdir / "claims.yaml").read_text(encoding="utf-8"))
    exp_doc = yaml.safe_load((pdir / "experiments.yaml").read_text(encoding="utf-8"))
    quotes = [c["locator"]["quote"] for c in claims_doc["claims"] if c["locator"].get("quote")]
    quotes.extend(d["quote"] for m in exp_doc.get("models", []) for d in m.get("models_disease", []))
    tfile = tmp_path / "PMC10724693.txt"
    tfile.write_text("\n".join(quotes), encoding="utf-8")
    v02_res = check_v02_entry(pdir, text_file=tfile)
    assert v02_res["result"] == "passed" and v02_res["errors"] == [], v02_res

    v01_pdir = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.1" / "papers" / "PMC1072" / "PMC10724693"
    v01_tdir = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.1" / "trusted_corpus"
    v01_links = yaml.safe_load((v01_pdir / "links.yaml").read_text(encoding="utf-8"))
    res = check_paper_dir(v01_pdir, repo_root=REPO_ROOT, trusted_text_dir=v01_tdir)
    assert res.passed, res.hard_errors
    assert res.hard_errors == []

    for label, mutation in (
        ("c10_context_exact", {"context_match": "exact"}),
        ("c10_proposed_same_exp", {"link_status": "proposed", "link_type": "same_experiment", "context_match": "exact"}),
    ):
        mut_dir = tmp_path / label
        shutil.copytree(v01_pdir, mut_dir)
        mut_doc = copy.deepcopy(v01_links)
        for lk in mut_doc["links"]:
            if lk["claim_id"] == "PMC10724693.c10":
                lk.update(mutation)
        (mut_dir / "links.yaml").write_text(yaml.safe_dump(mut_doc, sort_keys=False), encoding="utf-8")
        mut_res = check_paper_dir(mut_dir, repo_root=REPO_ROOT, trusted_text_dir=v01_tdir)
        assert not mut_res.passed, f"check_paper_dir unexpectedly passed mutation {label}"
        assert any("PMC10724693.c10" in err for err in mut_res.hard_errors)
