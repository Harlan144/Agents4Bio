"""KAN-111: survival adapter contract, event-table expansion, KM/log-rank, and Cox PH models."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sys

import numpy as np
import pandas as pd
import pytest
from statsmodels.duration.hazard_regression import PHReg
from statsmodels.duration.survfunc import SurvfuncRight, survdiff
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_ROOT = REPO_ROOT / "examples"
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.ast_guard import lint_adapter_ast  # noqa: E402
from a4b.checker import check_dataset_dir, check_dataset_tables, hash_tables, parse_dataset_to_tables  # noqa: E402
from a4b.disease_view import classify_recomputed_link  # noqa: E402
from a4b.models import (  # noqa: E402
    LOW_N_STATUS,
    fit_cox_ph,
    fit_kaplan_meier_and_logrank,
    fit_survival_contrast,
    run_dataset_models,
    run_models_from_tables,
)
from a4b.registry import Registry  # noqa: E402
from a4b.schema_validator import load_and_validate  # noqa: E402
from a4b.sdk import expand_survival_event_table, survival_matrix  # noqa: E402


# Classic Freireich (1963) / Gehan (1965) 6-MP vs Control acute leukemia remission times (weeks).
FREIREICH_TIME_TRT = np.array([6, 6, 6, 6, 7, 9, 10, 10, 11, 13, 16, 17, 19, 20, 22, 23, 25, 32, 32, 34, 35], dtype=float)
FREIREICH_EVENT_TRT = np.array([1, 1, 1, 0, 1, 0, 1, 0, 0, 1, 1, 0, 0, 0, 1, 1, 0, 0, 0, 0, 0], dtype=int)
FREIREICH_TIME_CTL = np.array([1, 1, 2, 2, 3, 4, 4, 5, 5, 8, 8, 8, 8, 11, 11, 12, 12, 15, 17, 22, 23], dtype=float)
FREIREICH_EVENT_CTL = np.ones(21, dtype=int)


def _sha256_bytes(path: Path) -> tuple[str, int]:
    raw = path.read_bytes()
    return hashlib.sha256(raw).hexdigest(), len(raw)


def _make_survival_dataset(
    root: Path,
    dataset_id: str,
    contrast_name: str,
    parse_code: str,
    input_files: dict[str, str],
    *,
    declared_scale: str = "time_to_event",
    expected_sample_count: int,
    contrast_overrides: dict | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for shared in ("registry", "schema", "concepts", "signatures"):
        dst = root / shared
        if not dst.exists():
            dst.symlink_to((EXAMPLES_ROOT / shared).resolve())

    ds = root / "datasets" / dataset_id
    (ds / "fixtures").mkdir(parents=True, exist_ok=True)
    (ds / "contrasts").mkdir(parents=True, exist_ok=True)
    (ds / "parse.py").write_text(parse_code, encoding="utf-8")

    sources = []
    for fname, content in input_files.items():
        fpath = ds / "fixtures" / fname
        fpath.write_text(content, encoding="utf-8")
        sha, nbytes = _sha256_bytes(fpath)
        sources.append({"url": None, "local_name": fname, "sha256": sha, "bytes": nbytes})

    manifest = {
        "schema_version": "0.1",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "dataset_id": dataset_id,
        "taxon": "NCBITaxon:10090",
        "modality": "OBI:0002186",
        "declared_scale": declared_scale,
        "unit_of_replication": "animal",
        "replicate_unit_evidence": "paper_text",
        "expected_sample_count": expected_sample_count,
        "sources": sources,
        "exclusions": [],
        "positive_controls": [],
        "parser": {"entrypoint": "parse.py:load_dataset"},
    }
    (ds / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    contrast = {
        "schema_version": "0.1",
        "contrast_id": f"{dataset_id}.{contrast_name}",
        "dataset_id": dataset_id,
        "question_title": "Does treatment alter overall survival?",
        "variable": {"kind": "drug", "target": "UNRESOLVED:test_agent"},
        "variable_type": "survival",
        "group_column": "treatment",
        "case_value": "treated",
        "reference_value": "control",
        "unit_of_replication": "animal",
        "outcome_feature_id": "UPHENO:0001001",
        "context": {"taxon": "NCBITaxon:10090", "anatomy": "UBERON:0000468", "model_system": "animal_in_vivo"},
    }
    if contrast_overrides:
        contrast.update(contrast_overrides)
    (ds / "contrasts" / f"{contrast_name}.yaml").write_text(yaml.safe_dump(contrast, sort_keys=False), encoding="utf-8")
    return ds


def test_freireich_leukemia_matches_statsmodels_reference_exactly() -> None:
    time = np.concatenate([FREIREICH_TIME_TRT, FREIREICH_TIME_CTL])
    event = np.concatenate([FREIREICH_EVENT_TRT, FREIREICH_EVENT_CTL])
    is_trt = np.concatenate([np.ones(21, dtype=bool), np.zeros(21, dtype=bool)])

    ref_stat, ref_lr_p = survdiff(time, event, is_trt.astype(float))
    ref_sf_trt = SurvfuncRight(FREIREICH_TIME_TRT, FREIREICH_EVENT_TRT)
    ref_sf_ctl = SurvfuncRight(FREIREICH_TIME_CTL, FREIREICH_EVENT_CTL)

    for ties in ("breslow", "efron"):
        ref_cox = PHReg(time, is_trt.astype(float)[:, None], status=event, ties=ties).fit()
        ref_ci = ref_cox.conf_int()[0]

        res = fit_survival_contrast(time, event, is_trt, ties=ties)
        assert res["n_treated"] == 21
        assert res["n_control"] == 21
        assert res["events_treated"] == 9
        assert res["events_control"] == 21
        assert res["median_treated"] == pytest.approx(float(ref_sf_trt.quantile(0.5)), abs=1e-12)
        assert res["median_control"] == pytest.approx(float(ref_sf_ctl.quantile(0.5)), abs=1e-12)
        assert res["median_treated"] == pytest.approx(23.0, abs=1e-12)
        assert res["median_control"] == pytest.approx(8.0, abs=1e-12)
        assert res["logrank_status"] == "estimable"
        assert res["test_name"] == "log_rank_two_sided"
        assert res["logrank_stat"] == pytest.approx(float(ref_stat), abs=1e-8)
        assert res["logrank_p_value"] == pytest.approx(float(ref_lr_p), abs=1e-8)
        # Pinned R survival 3.8.3 constants for Freireich 6-MP
        assert res["logrank_stat"] == pytest.approx(16.79294099, abs=1e-7)
        assert res["logrank_p_value"] == pytest.approx(4.168809109e-05, abs=1e-10)
        assert res["rmst_tau"] == pytest.approx(23.0, abs=1e-12)
        assert res["rmst_treated"] == pytest.approx(17.9092437, abs=1e-6)
        assert res["rmst_control"] == pytest.approx(8.666666667, abs=1e-6)

        cox = res["cox"]
        assert cox["status"] == "estimable"
        assert cox["test_name"] == f"cox_ph_wald_two_sided_{ties}"
        assert cox["n_treated"] == 21
        assert cox["n_control"] == 21
        assert cox["events_treated"] == 9
        assert cox["events_control"] == 21
        assert cox["log_hr"] == pytest.approx(float(ref_cox.params[0]), abs=1e-8)
        assert cox["effect"] == pytest.approx(float(ref_cox.params[0]), abs=1e-8)
        assert cox["std_error"] == pytest.approx(float(ref_cox.bse[0]), abs=1e-8)
        assert cox["p_value"] == pytest.approx(float(ref_cox.pvalues[0]), abs=1e-8)
        assert cox["ci_low"] == pytest.approx(float(ref_ci[0]), abs=1e-8)
        assert cox["ci_high"] == pytest.approx(float(ref_ci[1]), abs=1e-8)
        if ties == "breslow":
            assert cox["log_hr"] == pytest.approx(-1.509191413, abs=1e-7)
            assert cox["std_error"] == pytest.approx(0.4095644064, abs=1e-7)
            assert cox["p_value"] == pytest.approx(0.0002288197991, abs=1e-9)
        else:
            assert cox["log_hr"] == pytest.approx(-1.572125149, abs=1e-7)
            assert cox["std_error"] == pytest.approx(0.4123967177, abs=1e-7)
            assert cox["p_value"] == pytest.approx(0.000137753762, abs=1e-9)


def test_cox_ph_with_covariates_matches_statsmodels_reference() -> None:
    rng = np.random.default_rng(17)
    n = 40
    is_trt = np.array([1] * 20 + [0] * 20, dtype=bool)
    sex = np.array(["female", "male"] * 20)
    age = rng.normal(12.0, 2.5, size=n)
    linpred = -0.9 * is_trt.astype(float) + 0.6 * (sex == "male").astype(float) + 0.15 * age
    time = np.round(rng.exponential(10.0 / np.exp(linpred)), 2) + 0.5
    event = rng.binomial(1, 0.8, size=n)
    event[0] = 1
    event[-1] = 1

    cov_df = pd.DataFrame({"sex": sex, "age": age})
    res = fit_cox_ph(time, event, is_trt, covariates=cov_df, ties="efron")

    exog_ref = np.column_stack([is_trt.astype(float), (sex == "male").astype(float), age])
    ref = PHReg(time, exog_ref, status=event, ties="efron").fit()
    assert res["status"] == "estimable"
    assert res["covariates_included"] == ["sex", "age"]
    assert res["log_hr"] == pytest.approx(float(ref.params[0]), abs=1e-8)
    assert res["std_error"] == pytest.approx(float(ref.bse[0]), abs=1e-8)
    assert res["p_value"] == pytest.approx(float(ref.pvalues[0]), abs=1e-8)


def test_expand_survival_event_table_long_and_wide_end_to_end(tmp_path: Path) -> None:
    # Build an event-coded aggregate table equivalent to Freireich (1963) without animal IDs.
    rows = []
    for grp, t_arr, e_arr in (
        ("treated", FREIREICH_TIME_TRT, FREIREICH_EVENT_TRT),
        ("control", FREIREICH_TIME_CTL, FREIREICH_EVENT_CTL),
    ):
        df_g = pd.DataFrame({"day": t_arr, "event": e_arr})
        for day, sub in df_g.groupby("day", sort=True):
            rows.append(
                {
                    "day": day,
                    "treatment": grp,
                    "events": int((sub["event"] == 1).sum()),
                    "censored": int((sub["event"] == 0).sum()),
                }
            )
    long_tbl = pd.DataFrame(rows)
    expanded_long = expand_survival_event_table(long_tbl, time_col="day", group_col="treatment")

    # Wide Source-Data layout with group_totals censoring remaining survivors at day 35.
    wide_tbl = pd.DataFrame(
        {
            "day": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 15, 16, 17, 19, 20, 22, 23, 25, 32, 34, 35],
            "trt_events": [0, 0, 0, 0, 0, 3, 1, 0, 0, 1, 0, 0, 1, 0, 1, 0, 0, 0, 1, 1, 0, 0, 0, 0],
            "trt_censored": [0, 0, 0, 0, 0, 1, 0, 0, 1, 1, 1, 0, 0, 0, 0, 1, 1, 1, 0, 0, 1, 2, 1, 1],
            "ctl_events": [2, 2, 1, 2, 2, 0, 0, 4, 0, 0, 2, 2, 0, 1, 0, 1, 0, 0, 1, 1, 0, 0, 0, 0],
        }
    )
    expanded_wide = expand_survival_event_table(
        wide_tbl,
        time_col="day",
        group_col="treatment",
        group_columns={"treated": ("trt_events", "trt_censored"), "control": "ctl_events"},
        group_totals={"treated": 21, "control": 21},
        censor_time=35,
    )
    pd.testing.assert_frame_equal(expanded_long, expanded_wide, check_exact=True)
    assert not expanded_wide["animal_ids_present"].any()
    assert expanded_wide.attrs["survival_metadata"]["groups"]["treated"] == {"n": 21, "events": 9, "censored": 12}
    assert expanded_wide.attrs["survival_metadata"]["groups"]["control"] == {"n": 21, "events": 21, "censored": 0}

    parse_code = (
        "from a4b import sdk\n\n"
        "def load_dataset(input_dir):\n"
        "    tbl = sdk.read_tsv(input_dir, 'survival_events.tsv')\n"
        "    samples_df = sdk.expand_survival_event_table(tbl, time_col='day', group_col='treatment')\n"
        "    matrix_df = sdk.survival_matrix(samples_df)\n"
        "    return samples_df, matrix_df\n"
    )
    assert lint_adapter_ast(parse_code) == []

    root = tmp_path / "repo"
    ds = _make_survival_dataset(
        root,
        "SRC_SURV_TEST",
        "trt_vs_ctl_survival",
        parse_code,
        {"survival_events.tsv": long_tbl.to_csv(sep="\t", index=False)},
        expected_sample_count=42,
        contrast_overrides={"time_unit": "week", "ties": "efron"},
    )

    out_dir = tmp_path / "out"
    receipt = run_dataset_models(ds, out_dir=out_dir, repo_root=root, execute_untrusted=True)
    assert any("design_note[SRC_SURV_TEST.trt_vs_ctl_survival]: survival_no_animal_ids" in f for f in receipt["soft_flags"])

    surv_info = receipt["info"]["survival_contrasts"]["SRC_SURV_TEST.trt_vs_ctl_survival"]
    assert surv_info["animal_ids_present"] is False
    assert surv_info["n_treated"] == 21
    assert surv_info["n_control"] == 21
    assert surv_info["events_treated"] == 9
    assert surv_info["events_control"] == 21
    assert "individual_level_pairing_with_molecular_or_clinical_measurements" in surv_info["unrecoverable_without_animal_ids"]
    assert "cross_panel_per_animal_covariate_adjustment" in surv_info["unrecoverable_without_animal_ids"]

    obs = pd.read_parquet(out_dir / "SRC_SURV_TEST.trt_vs_ctl_survival.parquet")
    assert set(obs["model_id"]) == {"m0_author", "m1_replicate_adjusted", "m2_composition_adjusted"}
    m1 = obs[obs["model_id"] == "m1_replicate_adjusted"].iloc[0]

    time_all = np.concatenate([FREIREICH_TIME_TRT, FREIREICH_TIME_CTL])
    event_all = np.concatenate([FREIREICH_EVENT_TRT, FREIREICH_EVENT_CTL])
    trt_all = np.concatenate([np.ones(21), np.zeros(21)])
    ref_cox = PHReg(time_all, trt_all[:, None], status=event_all, ties="efron").fit()
    ref_stat, ref_lr_p = survdiff(time_all, event_all, trt_all)

    assert m1["model_status"] == "estimable"
    assert m1["effect_metric"] == "log_HR"
    assert float(m1["effect"]) == pytest.approx(float(ref_cox.params[0]), abs=1e-7)
    assert float(m1["std_error"]) == pytest.approx(float(ref_cox.bse[0]), abs=1e-7)
    assert float(m1["p_value"]) == pytest.approx(float(ref_cox.pvalues[0]), abs=1e-7)
    assert float(m1["logrank_stat"]) == pytest.approx(float(ref_stat), abs=1e-7)
    assert float(m1["logrank_p_value"]) == pytest.approx(float(ref_lr_p), abs=1e-7)
    assert int(m1["n_treated"]) == 21
    assert int(m1["n_control"]) == 21
    assert int(m1["events_treated"]) == 9
    assert int(m1["events_control"]) == 21
    assert bool(m1["animal_ids_present"]) is False
    assert json.loads(m1["covariates_included"]) == []
    expected_auto_dropped = {
        "batch": "not_measured: no column in sample table",
        "sex": "not_measured: no column in sample table",
        "depth": "not_measured: no column in sample table",
    }
    assert receipt["contrast_covariates"]["SRC_SURV_TEST.trt_vs_ctl_survival"] == {
        "included": [],
        "dropped": expected_auto_dropped,
    }
    m0 = obs[obs["model_id"] == "m0_author"].iloc[0]
    assert json.loads(m0["covariates_dropped"]) == {}
    assert json.loads(m1["covariates_dropped"]) == expected_auto_dropped
    assert "pairing" in m1["design_note"]

    m2 = obs[obs["model_id"] == "m2_composition_adjusted"].iloc[0]
    assert m2["model_status"] == "not_estimable_no_marker"
    assert json.loads(m2["covariates_dropped"]) == expected_auto_dropped
    assert pd.isna(m2["effect"])


def test_per_animal_covariate_adjustment_and_logrank_author_spec(tmp_path: Path) -> None:
    rng = np.random.default_rng(7)
    n_per = 12
    sex = (["female", "male"] * n_per)
    is_trt = np.array([True] * n_per + [False] * n_per)
    rate = np.exp(-0.8 * is_trt.astype(float) + 0.9 * (np.array(sex) == "male").astype(float))
    time = np.round(rng.exponential(10.0 / rate), 2) + 0.5
    event = np.where(np.arange(2 * n_per) % 5 == 0, 0, 1)

    animal_df = pd.DataFrame(
        {
            "sample_id": [f"M{i:02d}" for i in range(1, 2 * n_per + 1)],
            "replicate_unit_id": [f"M{i:02d}" for i in range(1, 2 * n_per + 1)],
            "treatment": ["treated" if x else "control" for x in is_trt],
            "sex": sex,
            "time": time,
            "event": event,
        }
    )
    parse_code = (
        "from a4b import sdk\n\n"
        "def load_dataset(input_dir):\n"
        "    samples_df = sdk.read_tsv(input_dir, 'animals.tsv')\n"
        "    matrix_df = sdk.survival_matrix(samples_df)\n"
        "    return samples_df, matrix_df\n"
    )
    root = tmp_path / "repo"
    ds = _make_survival_dataset(
        root,
        "ANI_SURV_01",
        "trt_vs_ctl",
        parse_code,
        {"animals.tsv": animal_df.to_csv(sep="\t", index=False)},
        expected_sample_count=2 * n_per,
        contrast_overrides={
            "author_model_spec": {"unit": "replicate", "test": "log_rank"},
        },
    )
    # sex column requires sex_evidence in manifest.yaml
    man_path = ds / "manifest.yaml"
    man = yaml.safe_load(man_path.read_text(encoding="utf-8"))
    man["sex_evidence"] = "paper_text"
    man_path.write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")

    out_dir = tmp_path / "out"
    receipt = run_dataset_models(ds, out_dir=out_dir, repo_root=root, execute_untrusted=True)
    assert not any("survival_no_animal_ids" in f for f in receipt["soft_flags"])
    expected_cov_meta = {
        "included": ["sex"],
        "dropped": {
            "batch": "not_measured: no column in sample table",
            "depth": "not_measured: no column in sample table",
        },
    }
    assert receipt["contrast_covariates"]["ANI_SURV_01.trt_vs_ctl"] == expected_cov_meta

    obs = pd.read_parquet(out_dir / "ANI_SURV_01.trt_vs_ctl.parquet").set_index("model_id")
    m0 = obs.loc["m0_author"]
    m1 = obs.loc["m1_replicate_adjusted"]

    assert m0["test_name"] == "log_rank_two_sided"
    assert float(m0["p_value"]) == pytest.approx(float(m0["logrank_p_value"]), abs=1e-12)
    assert json.loads(m0["covariates_included"]) == []
    assert json.loads(m0["covariates_dropped"]) == {}

    assert m1["test_name"] == "cox_ph_wald_two_sided_breslow"
    assert json.loads(m1["covariates_included"]) == ["sex"]
    assert json.loads(m1["covariates_dropped"]) == expected_cov_meta["dropped"]
    assert float(m1["effect"]) != pytest.approx(float(m0["effect"]), abs=1e-4)
    assert bool(m1["animal_ids_present"]) is True


def test_zero_event_arm_and_separation_return_not_estimable(tmp_path: Path) -> None:
    # PMC13543902-style panel: treated arm has 60% mortality (6/10), control arm has 0/10 deaths.
    agg = pd.DataFrame(
        {
            "week": [4, 6, 8, 10],
            "ko_events": [2, 2, 2, 0],
            "ko_censored": [0, 0, 0, 4],
            "ctl_events": [0, 0, 0, 0],
            "ctl_censored": [0, 0, 0, 10],
        }
    )
    parse_code = (
        "from a4b import sdk\n\n"
        "def load_dataset(input_dir):\n"
        "    tbl = sdk.read_tsv(input_dir, 'fig4c.tsv')\n"
        "    samples_df = sdk.expand_survival_event_table(\n"
        "        tbl, time_col='week', group_col='treatment',\n"
        "        group_columns={'treated': ('ko_events', 'ko_censored'), 'control': ('ctl_events', 'ctl_censored')},\n"
        "    )\n"
        "    return samples_df, sdk.survival_matrix(samples_df)\n"
    )
    root = tmp_path / "repo"
    ds = _make_survival_dataset(
        root,
        "ZERO_ARM_01",
        "ko_vs_ctl",
        parse_code,
        {"fig4c.tsv": agg.to_csv(sep="\t", index=False)},
        expected_sample_count=20,
    )
    out_dir = tmp_path / "out"
    receipt = run_dataset_models(ds, out_dir=out_dir, repo_root=root, execute_untrusted=True)
    assert any("survival_zero_events_arm" in f for f in receipt["soft_flags"])

    obs = pd.read_parquet(out_dir / "ZERO_ARM_01.ko_vs_ctl.parquet").set_index("model_id")
    for mid in ("m0_author", "m1_replicate_adjusted"):
        row = obs.loc[mid]
        assert row["model_status"] == "not_estimable_zero_events_arm"
        assert pd.isna(row["effect"])
        assert pd.isna(row["std_error"])
        assert pd.isna(row["p_value"])
        assert row["logrank_status"] == "estimable"
        assert np.isfinite(float(row["logrank_stat"])) and float(row["logrank_p_value"]) < 0.05
        assert int(row["events_treated"]) == 6 and int(row["events_control"]) == 0

    # Complete separation (all treated events before all control events) -> not_estimable, never inf/nan
    sep_t = np.array([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], dtype=float)
    sep_e = np.ones(10, dtype=int)
    sep_g = np.array([1, 1, 1, 1, 1, 0, 0, 0, 0, 0], dtype=bool)
    cox_sep = fit_cox_ph(sep_t, sep_e, sep_g)
    assert cox_sep["status"].startswith("not_estimable_")
    assert np.isnan(cox_sep["effect"]) and np.isnan(cox_sep["std_error"])

    # Quasi-separation where PHReg diverges to ~27 / SE ~5e5 -> caught cleanly as not_estimable
    q_t = np.array([1, 2, 3, 4, 5, 2, 3, 8, 9, 10], dtype=float)
    q_e = np.array([1, 1, 1, 0, 0, 0, 0, 0, 0, 1], dtype=int)
    cox_q = fit_cox_ph(q_t, q_e, sep_g)
    assert cox_q["status"].startswith("not_estimable_")
    assert np.isnan(cox_q["effect"]) and np.isnan(cox_q["std_error"])

    # Both arms 0 events -> not_estimable_no_events for both Cox and log-rank
    km0 = fit_kaplan_meier_and_logrank(sep_t, np.zeros(10, dtype=int), sep_g)
    cox0 = fit_cox_ph(sep_t, np.zeros(10, dtype=int), sep_g)
    assert km0["logrank_status"] == "not_estimable_no_events"
    assert cox0["status"] == "not_estimable_no_events"


def test_low_n_survival_contrast_is_descriptive_only(tmp_path: Path) -> None:
    small_df = pd.DataFrame(
        {
            "sample_id": ["T1", "T2", "C1", "C2"],
            "replicate_unit_id": ["T1", "T2", "C1", "C2"],
            "treatment": ["treated", "treated", "control", "control"],
            "time": [3.0, 5.0, 6.0, 8.0],
            "event": [1, 1, 1, 0],
        }
    )
    parse_code = (
        "from a4b import sdk\n\n"
        "def load_dataset(input_dir):\n"
        "    s = sdk.read_tsv(input_dir, 'small.tsv')\n"
        "    return s, sdk.survival_matrix(s)\n"
    )
    root = tmp_path / "repo"
    ds = _make_survival_dataset(
        root,
        "LOW_N_SURV",
        "small",
        parse_code,
        {"small.tsv": small_df.to_csv(sep="\t", index=False)},
        expected_sample_count=4,
    )
    out_dir = tmp_path / "out"
    receipt = run_dataset_models(ds, out_dir=out_dir, repo_root=root, execute_untrusted=True)
    assert any("low_n (n_case=2, n_ref=2 replicate units)" in f for f in receipt["soft_flags"])

    obs = pd.read_parquet(out_dir / "LOW_N_SURV.small.parquet").set_index("model_id")
    m1 = obs.loc["m1_replicate_adjusted"]
    assert m1["model_status"] == LOW_N_STATUS
    assert pd.isna(m1["effect"])
    assert pd.isna(m1["p_value"])
    assert pd.isna(m1["std_error"])
    assert int(m1["n_treated"]) == 2 and int(m1["n_control"]) == 2


def test_fail_loud_guards_for_event_tables_checker_and_schemas(tmp_path: Path) -> None:
    # 1. expand_survival_event_table fail-loud guards
    with pytest.raises(ValueError, match="non-empty"):
        expand_survival_event_table(pd.DataFrame())
    with pytest.raises(ValueError, match=">= 0"):
        expand_survival_event_table(pd.DataFrame({"time": [-1, 2], "group": ["a", "b"], "events": [1, 1]}))
    with pytest.raises(ValueError, match="at least 2 non-empty groups"):
        expand_survival_event_table(
            pd.DataFrame({"time": [1, 2], "group": ["a", "a"], "events": [1, 1]}),
            censored_col=None,
        )
    with pytest.raises(ValueError, match="all-censored"):
        expand_survival_event_table(
            pd.DataFrame({"time": [1, 2], "group": ["a", "b"], "events": [0, 0], "censored": [3, 3]})
        )
    with pytest.raises(ValueError, match="all-censored arm"):
        expand_survival_event_table(
            pd.DataFrame({"time": [1, 2], "group": ["a", "b"], "events": [2, 0], "censored": [0, 3]}),
            strict_nonzero_arm_events=True,
        )
    with pytest.raises(ValueError, match="integer"):
        expand_survival_event_table(
            pd.DataFrame({"time": [1, 2], "group": ["a", "b"], "events": [1.5, 1]}),
            censored_col=None,
        )
    with pytest.raises(ValueError, match=">= 0"):
        expand_survival_event_table(
            pd.DataFrame({"time": [1, 2], "group": ["a", "b"], "events": [-1, 1]}),
            censored_col=None,
        )
    with pytest.raises(ValueError, match="exceeds group_totals"):
        expand_survival_event_table(
            pd.DataFrame({"time": [1, 2], "group": ["a", "b"], "events": [5, 2]}),
            censored_col=None,
            group_totals={"a": 3, "b": 4},
        )

    # 2. checker fail-loud guards on negative time, non-binary event, missing columns, invalid schemas
    reg = Registry.load(EXAMPLES_ROOT)
    base_manifest = {
        "schema_version": "0.1",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "dataset_id": "CHK_SURV",
        "taxon": "NCBITaxon:10090",
        "modality": "OBI:0002186",
        "declared_scale": "time_to_event",
        "unit_of_replication": "animal",
        "replicate_unit_evidence": "paper_text",
        "expected_sample_count": 6,
        "sources": [{"url": None, "local_name": "a.tsv", "sha256": "0" * 64, "bytes": 1}],
        "exclusions": [],
        "positive_controls": [],
        "parser": {"entrypoint": "parse.py:load_dataset"},
    }
    base_contrast = {
        "schema_version": "0.1",
        "contrast_id": "CHK_SURV.c1",
        "dataset_id": "CHK_SURV",
        "question_title": "Survival?",
        "variable": {"kind": "drug"},
        "variable_type": "survival",
        "group_column": "treatment",
        "case_value": "treated",
        "reference_value": "control",
        "unit_of_replication": "animal",
        "context": {"taxon": "NCBITaxon:10090"},
    }
    assert load_and_validate(base_manifest, "dataset_manifest.schema.json", REPO_ROOT) == []
    assert load_and_validate({**base_contrast, "ties": "efron", "author_model_spec": {"unit": "replicate", "test": "log_rank"}}, "contrast.schema.json", REPO_ROOT) == []
    assert load_and_validate({**base_contrast, "ties": "invalid_ties"}, "contrast.schema.json", REPO_ROOT) != []
    assert load_and_validate({**base_contrast, "unknown_key": 1}, "contrast.schema.json", REPO_ROOT) != []

    good_samples = pd.DataFrame(
        {
            "sample_id": ["S1", "S2", "S3", "S4", "S5", "S6"],
            "replicate_unit_id": ["S1", "S2", "S3", "S4", "S5", "S6"],
            "treatment": ["treated", "treated", "treated", "control", "control", "control"],
            "time": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
            "event": [1, 1, 0, 1, 0, 0],
        }
    )
    good_matrix = survival_matrix(good_samples)
    res_ok, _ = check_dataset_tables(base_manifest, [base_contrast], good_samples, good_matrix, reg)
    assert res_ok.passed, res_ok.hard_errors

    bad_neg = good_samples.copy()
    bad_neg.loc[0, "time"] = -0.5
    res_neg, _ = check_dataset_tables(base_manifest, [base_contrast], bad_neg, survival_matrix(bad_neg), reg)
    assert not res_neg.passed and any("negative time" in e for e in res_neg.hard_errors)

    bad_evt = good_samples.copy()
    bad_evt.loc[0, "event"] = 2
    res_evt, _ = check_dataset_tables(base_manifest, [base_contrast], bad_evt, survival_matrix(bad_evt), reg)
    assert not res_evt.passed and any("non-binary event" in e for e in res_evt.hard_errors)

    bad_bool_evt = good_samples.copy()
    bad_bool_evt["event"] = [True, False, True, False, True, False]
    res_bool, _ = check_dataset_tables(base_manifest, [base_contrast], bad_bool_evt, good_matrix.drop(index=["event"]), reg)
    assert not res_bool.passed and any("non-binary event" in e for e in res_bool.hard_errors)

    bad_scale_res, _ = check_dataset_tables(
        base_manifest, [{**base_contrast, "variable_type": "two_group"}], good_samples, good_matrix, reg
    )
    assert not bad_scale_res.passed and any("time_to_event" in e for e in bad_scale_res.hard_errors)

    # Conflicting time/event across technical replicates of the same replicate_unit_id fails loudly
    dup_conflict = good_samples.copy()
    dup_conflict.loc[1, "replicate_unit_id"] = "S1"
    res_dup, _ = check_dataset_tables(base_manifest, [base_contrast], dup_conflict, survival_matrix(dup_conflict), reg)
    assert not res_dup.passed and any("conflicting group, time, or event" in e for e in res_dup.hard_errors)

    # Contradicting animal_ids_present=true against samples_df False fails loudly
    contra_ids = good_samples.copy()
    contra_ids["animal_ids_present"] = False
    res_ids, _ = check_dataset_tables(
        base_manifest,
        [{**base_contrast, "animal_ids_present": True}],
        contra_ids,
        survival_matrix(contra_ids),
        reg,
    )
    assert not res_ids.passed and any("animal_ids_present=true" in e for e in res_ids.hard_errors)

    # AST guard rejects private attribute access on sdk (e.g. sdk._pathlib / sdk._pd)
    assert lint_adapter_ast(
        "from a4b import sdk\ndef load_dataset(d):\n    return list(sdk._pathlib.Path('/etc').iterdir()), None\n"
    )
    assert lint_adapter_ast(
        "from a4b import sdk\ndef load_dataset(d):\n    return sdk._pd.read_csv('x.csv'), None\n"
    )


def test_step1_step2_split_and_mixed_phenotype_plus_survival(tmp_path: Path) -> None:
    agg = pd.DataFrame(
        {
            "day": [2, 4, 6, 8, 2, 8],
            "treatment": ["treated", "treated", "treated", "treated", "control", "control"],
            "events": [1, 2, 1, 1, 0, 2],
            "censored": [0, 0, 0, 1, 0, 4],
        }
    )
    parse_code = (
        "from a4b import sdk\n\n"
        "def load_dataset(input_dir):\n"
        "    tbl = sdk.read_tsv(input_dir, 'events.tsv')\n"
        "    s = sdk.expand_survival_event_table(tbl, time_col='day', group_col='treatment')\n"
        "    bw = sdk.read_tsv(input_dir, 'weights.tsv').set_index('feature_id')\n"
        "    return s, bw[list(s['sample_id'])]\n"
    )
    # Build matching per-unit body weight matrix alongside the expanded survival samples
    expanded = expand_survival_event_table(agg, time_col="day", group_col="treatment")
    bw_vals = [18.0 + i * 0.2 if g == "treated" else 22.0 + i * 0.2 for i, g in enumerate(expanded["treatment"])]
    bw_df = pd.DataFrame([bw_vals], columns=list(expanded["sample_id"]))
    bw_df.insert(0, "feature_id", ["UNRESOLVED:body_weight_g"])

    root = tmp_path / "repo"
    ds = _make_survival_dataset(
        root,
        "MIXED_SURV",
        "surv",
        parse_code,
        {"events.tsv": agg.to_csv(sep="\t", index=False), "weights.tsv": bw_df.to_csv(sep="\t", index=False)},
        declared_scale="phenotype_measurements",
        expected_sample_count=len(expanded),
    )
    bw_contrast = {
        "schema_version": "0.1",
        "contrast_id": "MIXED_SURV.bw",
        "dataset_id": "MIXED_SURV",
        "question_title": "Does treatment alter body weight?",
        "variable": {"kind": "drug"},
        "variable_type": "two_group",
        "group_column": "treatment",
        "case_value": "treated",
        "reference_value": "control",
        "unit_of_replication": "animal",
        "context": {"taxon": "NCBITaxon:10090"},
    }
    (ds / "contrasts" / "bw.yaml").write_text(yaml.safe_dump(bw_contrast, sort_keys=False), encoding="utf-8")

    check_res, _ = check_dataset_dir(ds, repo_root=root, execute_untrusted=True)
    assert check_res.passed, check_res.hard_errors

    tables_dir = tmp_path / "tables"
    out_dir = tmp_path / "out"
    parse_dataset_to_tables(ds, tables_dir, repo_root=root, execute_untrusted=True)
    (ds / "parse.py").unlink()  # Step 2 must run with parse.py absent
    receipt = run_models_from_tables(ds, tables_dir, out_dir, hash_tables(tables_dir), repo_root=root)

    assert set(receipt["vector_files"]) == {"MIXED_SURV.surv.parquet", "MIXED_SURV.bw.parquet"}
    assert any("survival_no_animal_ids" in f for f in receipt["soft_flags"])

    surv_obs = pd.read_parquet(out_dir / "MIXED_SURV.surv.parquet").set_index("model_id")
    assert surv_obs.loc["m1_replicate_adjusted", "effect_metric"] == "log_HR"
    assert bool(surv_obs.loc["m1_replicate_adjusted", "animal_ids_present"]) is False

    bw_obs = pd.read_parquet(out_dir / "MIXED_SURV.bw.parquet")
    assert set(bw_obs["effect_metric"]) == {"mean_difference"}
    assert set(bw_obs.loc[bw_obs["model_id"] == "m1_replicate_adjusted", "model_status"]) == {"estimable"}


def test_fit_cox_ph_complete_case_nan_makes_covariate_constant_regression() -> None:
    # Exact regression case: c1 varies overall, but dropping rows with c2=NaN makes c1 constant.
    time = np.array([2.0, 4.0, 6.0, 8.0, 10.0, 3.0, 5.0, 7.0, 9.0, 11.0, 12.0, 13.0], dtype=float)
    event = np.array([1, 1, 1, 0, 1, 1, 1, 0, 1, 1, 1, 1], dtype=int)
    is_trt = np.array([1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 1, 0], dtype=bool)
    c1 = np.array([2.0] * 10 + [1.0, 1.0], dtype=float)
    c2 = np.array([0.1, 0.4, 0.2, 0.8, 0.5, 0.3, 0.7, 0.6, 0.9, 1.1, np.nan, np.nan], dtype=float)

    cov_df = pd.DataFrame({"c1": c1, "c2": c2})
    ref_exog = np.column_stack([is_trt[:10].astype(float), c2[:10]])

    for ties in ("breslow", "efron"):
        res = fit_cox_ph(time, event, is_trt, covariates=cov_df, ties=ties)
        ref = PHReg(time[:10], ref_exog, status=event[:10], ties=ties).fit()

        assert res["status"] == "estimable"
        assert res["n_treated"] == 5 and res["n_control"] == 5
        assert res["covariates_included"] == ["c2"]
        assert "c1" in res["covariates_dropped"]
        assert res["log_hr"] == pytest.approx(float(ref.params[0]), abs=1e-10)
        assert res["std_error"] == pytest.approx(float(ref.bse[0]), abs=1e-10)
        assert res["p_value"] == pytest.approx(float(ref.pvalues[0]), abs=1e-10)

    # Categorical batch becoming constant after c2=NaN complete-case filtering is also dropped cleanly.
    batch = np.array(["B1"] * 10 + ["B2", "B2"], dtype=object)
    res_cat = fit_cox_ph(time, event, is_trt, covariates=pd.DataFrame({"batch": batch, "c2": c2}), ties="breslow")
    ref_cat = PHReg(time[:10], ref_exog, status=event[:10], ties="breslow").fit()
    assert res_cat["status"] == "estimable"
    assert res_cat["covariates_included"] == ["c2"]
    assert "batch" in res_cat["covariates_dropped"]
    assert res_cat["std_error"] == pytest.approx(float(ref_cat.bse[0]), abs=1e-10)

    # Shifted-collinear covariate (non-zero in uncentered rank, singular after centering) is caught as collinear.
    collinear_cov = pd.DataFrame({"shift": np.where(is_trt, 10.0, 20.0)})
    res_col = fit_cox_ph(time, event, is_trt, covariates=collinear_cov)
    assert res_col["status"] == "not_estimable_collinear"
    assert np.isnan(res_col["effect"])
    assert res_col["covariates_included"] == []

    # Numeric covariate stored as string/object dtype is parsed numerically rather than one-hot encoded.
    c2_num = np.array([0.1, 0.4, 0.2, 0.8, 0.5, 0.3, 0.7, 0.6, 0.9, 1.1, 1.2, 1.3], dtype=float)
    c2_str = pd.Series([f"{v:.2f}" for v in c2_num], dtype=object)
    res_num = fit_cox_ph(time, event, is_trt, covariates=pd.DataFrame({"age": c2_num}))
    res_str = fit_cox_ph(time, event, is_trt, covariates=pd.DataFrame({"age": c2_str}))
    assert res_str["status"] == "estimable"
    assert res_str["log_hr"] == pytest.approx(res_num["log_hr"], abs=1e-10)
    assert res_str["std_error"] == pytest.approx(res_num["std_error"], abs=1e-10)

    with pytest.raises(ValueError):
        fit_cox_ph(
            time,
            event,
            is_trt,
            covariates=pd.DataFrame({"age": pd.Series([f"{v:.2f}" for v in c2_num[:11]] + ["bad"], dtype=object)}),
        )


def test_survival_house_rule_covariates_dropped_and_animal_ids_false(tmp_path: Path) -> None:
    rng = np.random.default_rng(29)
    n_units = 16
    unit_ids = [f"A{i:02d}" for i in range(n_units)]
    trt = ["treated"] * 8 + ["control"] * 8
    batch = [1, 1, 2, 2, 3, 3, 1, 2, 1, 1, 2, 2, 3, 3, 1, 2]
    sex = ["female"] * 8 + ["male"] * 8  # Confounded with treatment unless declared in dropped_covariates
    depth = np.linspace(100.0, 250.0, n_units)
    linpred = -0.7 * np.array([1.0 if t == "treated" else 0.0 for t in trt]) + 0.01 * depth
    u_time = np.round(rng.exponential(12.0 / np.exp(linpred)), 2) + 0.5
    u_event = np.where(np.arange(n_units) % 6 == 0, 0, 1)

    # Expand to 2 technical replicates per animal to verify m2 replicate-unit mean composition marker mapping.
    rows = []
    marker_vals = {}
    for idx in range(n_units):
        uid = unit_ids[idx]
        for lane, delta in (("L1", -0.5), ("L2", 0.5)):
            sid = f"{uid}_{lane}"
            rows.append(
                {
                    "sample_id": sid,
                    "replicate_unit_id": uid,
                    "treatment": trt[idx],
                    "batch": batch[idx],
                    "sex": sex[idx],
                    "depth": depth[idx] + delta,
                    "time": u_time[idx],
                    "event": u_event[idx],
                }
            )
            marker_vals[sid] = 5.0 + 0.3 * (idx % 5) + 0.15 * np.sin(idx) + delta

    samples_df = pd.DataFrame(rows)
    marker_row = pd.DataFrame(
        [[marker_vals[sid] for sid in samples_df["sample_id"]]],
        index=pd.Index(["UNRESOLVED:comp_marker"], name="feature_id"),
        columns=list(samples_df["sample_id"]),
    )
    surv_mat = survival_matrix(samples_df)
    full_mat = pd.concat([surv_mat, marker_row], axis=0)

    parse_code = (
        "from a4b import sdk\n\n"
        "def load_dataset(input_dir):\n"
        "    s = sdk.read_tsv(input_dir, 'samples.tsv')\n"
        "    m = sdk.read_tsv(input_dir, 'matrix.tsv').set_index('feature_id')\n"
        "    return s, m\n"
    )
    root = tmp_path / "repo"

    # 1. Legacy 'covariates' key is rejected by schema and checker.
    ds_legacy = _make_survival_dataset(
        root / "legacy",
        "SURV_68_LEG",
        "c",
        parse_code,
        {
            "samples.tsv": samples_df.to_csv(sep="\t", index=False),
            "matrix.tsv": full_mat.reset_index().to_csv(sep="\t", index=False),
        },
        expected_sample_count=len(samples_df),
        contrast_overrides={"covariates": ["batch"]},
    )
    res_leg, _ = check_dataset_dir(ds_legacy, repo_root=root / "legacy", execute_untrusted=False)
    assert not res_leg.passed and any("SCHEMA[c.yaml]" in e for e in res_leg.hard_errors)

    # 2. Partly missing house covariate without dropped_covariates fails loudly.
    bad_samples = samples_df.copy()
    bad_samples.loc[0, "batch"] = np.nan
    ds_blank = _make_survival_dataset(
        root / "blank",
        "SURV_68_BLK",
        "c",
        parse_code,
        {
            "samples.tsv": bad_samples.to_csv(sep="\t", index=False),
            "matrix.tsv": full_mat.reset_index().to_csv(sep="\t", index=False),
        },
        expected_sample_count=len(bad_samples),
    )
    man_b = yaml.safe_load((ds_blank / "manifest.yaml").read_text(encoding="utf-8"))
    man_b["sex_evidence"] = "paper_text"
    (ds_blank / "manifest.yaml").write_text(yaml.safe_dump(man_b, sort_keys=False), encoding="utf-8")
    res_blank, _ = check_dataset_dir(ds_blank, repo_root=root / "blank", execute_untrusted=True)
    assert not res_blank.passed and any("house covariate 'batch' is partly missing" in e for e in res_blank.hard_errors)

    # 3. Valid dropped_covariates excludes confounded sex, treats integer batch as categorical, and averages m2 marker.
    drop_reason = "collinear_with_group: 100% confounded with treatment arm"
    ds_ok = _make_survival_dataset(
        root / "ok",
        "SURV_68_OK",
        "c",
        parse_code,
        {
            "samples.tsv": samples_df.to_csv(sep="\t", index=False),
            "matrix.tsv": full_mat.reset_index().to_csv(sep="\t", index=False),
        },
        expected_sample_count=len(samples_df),
        contrast_overrides={
            "dropped_covariates": {"sex": drop_reason},
            "composition_marker_column": "UNRESOLVED:comp_marker",
        },
    )
    man_ok = yaml.safe_load((ds_ok / "manifest.yaml").read_text(encoding="utf-8"))
    man_ok["sex_evidence"] = "paper_text"
    (ds_ok / "manifest.yaml").write_text(yaml.safe_dump(man_ok, sort_keys=False), encoding="utf-8")

    out_ok = tmp_path / "out_ok"
    rec_ok = run_dataset_models(ds_ok, out_ok, repo_root=root / "ok", execute_untrusted=True)
    assert rec_ok["contrast_covariates"]["SURV_68_OK.c"] == {
        "included": ["batch", "depth"],
        "dropped": {"sex": drop_reason},
    }
    obs_ok = pd.read_parquet(out_ok / "SURV_68_OK.c.parquet").set_index("model_id")
    m1_ok = obs_ok.loc["m1_replicate_adjusted"]
    m2_ok = obs_ok.loc["m2_composition_adjusted"]
    assert m1_ok["model_status"] == "estimable"
    assert json.loads(m1_ok["covariates_included"]) == ["batch", "depth"]
    assert json.loads(m1_ok["covariates_dropped"]) == {"sex": drop_reason}
    assert m2_ok["model_status"] == "estimable"
    assert json.loads(m2_ok["covariates_included"]) == ["batch", "depth", "UNRESOLVED:comp_marker"]
    assert json.loads(m2_ok["covariates_dropped"]) == {"sex": drop_reason}

    # Match standalone PHReg on replicate units (batch dummies + unit-mean depth + unit-mean marker).
    is_trt_u = np.array([1.0 if t == "treated" else 0.0 for t in trt])
    b2_u = np.array([1.0 if b == 2 else 0.0 for b in batch])
    b3_u = np.array([1.0 if b == 3 else 0.0 for b in batch])
    comp_u = np.array([5.0 + 0.3 * (idx % 5) + 0.15 * np.sin(idx) for idx in range(n_units)])
    ref_m1 = PHReg(u_time, np.column_stack([is_trt_u, b2_u, b3_u, depth]), status=u_event, ties="breslow").fit()
    ref_m2 = PHReg(u_time, np.column_stack([is_trt_u, b2_u, b3_u, depth, comp_u]), status=u_event, ties="breslow").fit()
    assert float(m1_ok["effect"]) == pytest.approx(float(ref_m1.params[0]), abs=1e-8)
    assert float(m1_ok["std_error"]) == pytest.approx(float(ref_m1.bse[0]), abs=1e-8)
    assert float(m2_ok["effect"]) == pytest.approx(float(ref_m2.params[0]), abs=1e-8)
    assert float(m2_ok["std_error"]) == pytest.approx(float(ref_m2.bse[0]), abs=1e-8)

    # 4. animal_ids_present=False with house covariates in samples_df emits unavailable flag and drops them cleanly.
    unit_no_id = samples_df[samples_df["sample_id"].str.endswith("_L1")].copy()
    unit_no_id["sample_id"] = unit_no_id["replicate_unit_id"]
    unit_no_id["animal_ids_present"] = False
    unit_no_id["sex"] = ["female", "male"] * (n_units // 2)
    ds_noid = _make_survival_dataset(
        root / "noid",
        "SURV_68_NOID",
        "c",
        (
            "from a4b import sdk\n\n"
            "def load_dataset(input_dir):\n"
            "    s = sdk.read_tsv(input_dir, 'samples.tsv')\n"
            "    return s, sdk.survival_matrix(s)\n"
        ),
        {"samples.tsv": unit_no_id.to_csv(sep="\t", index=False)},
        expected_sample_count=len(unit_no_id),
        contrast_overrides={"animal_ids_present": False},
    )
    man_n = yaml.safe_load((ds_noid / "manifest.yaml").read_text(encoding="utf-8"))
    man_n["sex_evidence"] = "paper_text"
    (ds_noid / "manifest.yaml").write_text(yaml.safe_dump(man_n, sort_keys=False), encoding="utf-8")
    out_noid = tmp_path / "out_noid"
    rec_noid = run_dataset_models(ds_noid, out_noid, repo_root=root / "noid", execute_untrusted=True)
    assert any("survival_covariates_unavailable_without_animal_ids" in f for f in rec_noid["soft_flags"])
    assert rec_noid["contrast_covariates"]["SURV_68_NOID.c"]["included"] == []
    assert set(rec_noid["contrast_covariates"]["SURV_68_NOID.c"]["dropped"]) == {"batch", "sex", "depth"}
    obs_noid = pd.read_parquet(out_noid / "SURV_68_NOID.c.parquet").set_index("model_id")
    assert json.loads(obs_noid.loc["m1_replicate_adjusted", "covariates_included"]) == []
    assert "sex" in json.loads(obs_noid.loc["m1_replicate_adjusted", "covariates_dropped"])


def test_r_reference_constants_plateau_medians_and_rmst_tail() -> None:
    # Pinned R survival 3.8.3 constants: heavy ties (25 vs 25)
    rng = np.random.default_rng(111)
    tt = np.ceil(rng.exponential(4.0, 25))
    tc = np.ceil(rng.exponential(2.5, 25))
    et = (rng.random(25) < 0.7).astype(int)
    ec = (rng.random(25) < 0.8).astype(int)
    t_heavy = np.concatenate([tt, tc])
    e_heavy = np.concatenate([et, ec])
    g_heavy = np.concatenate([np.ones(25, dtype=bool), np.zeros(25, dtype=bool)])

    km_heavy = fit_kaplan_meier_and_logrank(t_heavy, e_heavy, g_heavy)
    assert km_heavy["logrank_stat"] == pytest.approx(8.723159363, abs=1e-7)
    assert km_heavy["logrank_p_value"] == pytest.approx(0.00314193106, abs=1e-9)
    assert km_heavy["median_treated"] == pytest.approx(4.0, abs=1e-12)
    assert km_heavy["median_control"] == pytest.approx(2.0, abs=1e-12)
    assert km_heavy["rmst_tau"] == pytest.approx(8.0, abs=1e-12)
    assert km_heavy["rmst_treated"] == pytest.approx(4.445292308, abs=1e-7)
    assert km_heavy["rmst_control"] == pytest.approx(2.673333333, abs=1e-7)

    cox_b = fit_cox_ph(t_heavy, e_heavy, g_heavy, ties="breslow")
    assert cox_b["log_hr"] == pytest.approx(-0.8532352202, abs=1e-7)
    assert cox_b["std_error"] == pytest.approx(0.3414359384, abs=1e-7)
    assert cox_b["p_value"] == pytest.approx(0.01245578881, abs=1e-8)

    cox_e = fit_cox_ph(t_heavy, e_heavy, g_heavy, ties="efron")
    assert cox_e["log_hr"] == pytest.approx(-0.9569280224, abs=1e-7)
    assert cox_e["std_error"] == pytest.approx(0.3404850348, abs=1e-7)
    assert cox_e["p_value"] == pytest.approx(0.004946692204, abs=1e-8)

    # Pinned R survival 3.8.3 constants: expanded event table with group_totals padding (kills s_group_totals_not_padded)
    agg = pd.DataFrame(
        {
            "day": [5, 10, 10, 15, 20, 25, 5, 10, 15, 15, 20, 30],
            "treatment": ["treated"] * 6 + ["control"] * 6,
            "events": [1, 2, 0, 1, 3, 0, 2, 3, 2, 1, 4, 1],
            "censored": [0, 0, 1, 1, 0, 2, 0, 1, 0, 0, 1, 2],
        }
    )
    exp = expand_survival_event_table(
        agg,
        time_col="day",
        group_col="treatment",
        group_totals={"treated": 14, "control": 20},
        censor_time=30,
    )
    assert len(exp) == 34
    assert exp.attrs["survival_metadata"]["padded_count"] == 6
    assert exp.attrs["survival_metadata"]["padded_by_group"] == {"treated": 3, "control": 3}
    assert exp.attrs["survival_metadata"]["censor_time"] == 30.0
    exp_res = fit_survival_contrast(exp["time"], exp["event"], exp["treatment"] == "treated", ties="efron")
    assert exp_res["logrank_stat"] == pytest.approx(0.4151588058, abs=1e-7)
    assert exp_res["logrank_p_value"] == pytest.approx(0.5193626447, abs=1e-8)
    assert exp_res["rmst_tau"] == pytest.approx(30.0, abs=1e-12)
    assert exp_res["rmst_treated"] == pytest.approx(21.52678571, abs=1e-7)
    assert exp_res["rmst_control"] == pytest.approx(19.94642857, abs=1e-7)
    assert exp_res["cox"]["log_hr"] == pytest.approx(-0.2821105851, abs=1e-7)
    assert exp_res["cox"]["std_error"] == pytest.approx(0.4691543665, abs=1e-7)

    # F1: KM median plateau midpoint matching R survival::survfit
    km_10 = fit_kaplan_meier_and_logrank(list(range(1, 11)) + list(range(1, 11)), [1] * 20, [1] * 10 + [0] * 10)
    assert km_10["median_treated"] == pytest.approx(5.5, abs=1e-12)
    km_plat = fit_kaplan_meier_and_logrank([1, 2, 3, 4, 5, 6, 1, 2, 3, 4], [1, 1, 1, 0, 1, 1, 1, 1, 0, 0], [1] * 6 + [0] * 4)
    assert km_plat["median_treated"] == pytest.approx(4.0, abs=1e-12)
    assert km_plat["median_control"] == pytest.approx(2.0, abs=1e-12)
    km_never = fit_kaplan_meier_and_logrank([1, 2, 3, 4, 1, 2, 4, 6], [1, 0, 0, 0, 1, 1, 1, 0], [1] * 4 + [0] * 4)
    assert np.isnan(km_never["median_treated"])
    assert km_never["median_control"] == pytest.approx(3.0, abs=1e-12)

    # F5: RMST tail past last event (kills m_rmst_tail_dropped and m_rmst_tau_max)
    km_tail = fit_kaplan_meier_and_logrank([2.0, 6.0, 1.0, 8.0], [1, 0, 1, 1], [1, 1, 0, 0])
    assert km_tail["rmst_tau"] == pytest.approx(6.0, abs=1e-12)
    assert km_tail["rmst_treated"] == pytest.approx(4.0, abs=1e-12)
    assert km_tail["rmst_control"] == pytest.approx(3.5, abs=1e-12)


def test_b1_b2_b3_b4_f3_f4_f6_f7_and_mutant_killers(tmp_path: Path) -> None:
    # B1: missing default 'censored' column raises loudly unless censored_col=None is explicit
    no_cens = pd.DataFrame({"day": [5, 10, 5, 10], "group": ["a", "a", "b", "b"], "events": [1, 1, 2, 0]})
    with pytest.raises(ValueError, match="Missing censored column 'censored'"):
        expand_survival_event_table(no_cens, time_col="day")
    bad_case_cens = no_cens.assign(Censored=[3, 0, 0, 4])
    with pytest.raises(ValueError, match="Missing censored column 'censored'"):
        expand_survival_event_table(bad_case_cens, time_col="day")
    ok_explicit_none = expand_survival_event_table(no_cens, time_col="day", censored_col=None)
    assert len(ok_explicit_none) == 4

    # B2 & F4: censor_time earlier than observed group time raises; mismatched group_totals keys raise
    agg_b2 = pd.DataFrame({"day": [5, 10, 20], "group": ["a", "a", "b"], "events": [1, 1, 2], "censored": [0, 0, 0]})
    with pytest.raises(ValueError, match="censor_time"):
        expand_survival_event_table(agg_b2, time_col="day", group_totals={"a": 5, "b": 5}, censor_time=3)
    with pytest.raises(ValueError, match="group_totals keys"):
        expand_survival_event_table(agg_b2, time_col="day", group_totals={"a": 5, "b": 5, "c": 2})

    # F6: all-tied uninformative design returns not_estimable_zero_variance for both log-rank and Cox PH
    for t_tied in ([0.0] * 4, [5.0] * 6):
        n_half = len(t_tied) // 2
        e_tied = [1] * len(t_tied)
        g_tied = [1] * n_half + [0] * n_half
        km_tied = fit_kaplan_meier_and_logrank(t_tied, e_tied, g_tied)
        assert km_tied["logrank_status"] == "not_estimable_zero_variance"
        assert np.isnan(km_tied["logrank_stat"]) and np.isnan(km_tied["logrank_p_value"])
        for ties in ("breslow", "efron"):
            cox_tied = fit_cox_ph(t_tied, e_tied, g_tied, ties=ties)
            assert cox_tied["status"] == "not_estimable_zero_variance"
            assert np.isnan(cox_tied["effect"]) and np.isnan(cox_tied["std_error"])

    # F5 mutant killers in models.py: insufficient df, negative time, non-binary event
    cox_df = fit_cox_ph([1.0, 2.0], [1, 1], [True, False])
    assert cox_df["status"] == "not_estimable_insufficient_df"
    assert np.isnan(cox_df["effect"])
    with pytest.raises(ValueError, match=">= 0"):
        fit_kaplan_meier_and_logrank([-1.0, 2.0], [1, 1], [1, 0])
    with pytest.raises(ValueError, match="binary 0/1"):
        fit_kaplan_meier_and_logrank([1.0, 2.0], [2, 1], [1, 0])
    with pytest.raises(ValueError, match=">= 0"):
        fit_cox_ph([-1.0, 2.0], [1, 1], [1, 0])
    with pytest.raises(ValueError, match="binary 0/1"):
        fit_cox_ph([1.0, 2.0], [2, 1], [1, 0])

    # F7: AST guard allows namedtuple _asdict() while keeping private attributes blocked
    ok_asdict = (
        "from a4b import sdk\n"
        "def load_dataset(d):\n"
        "    df = sdk.read_tsv(d, 'x.tsv')\n"
        "    rows = [r._asdict() for r in df.itertuples(index=False)]\n"
        "    return df, sdk.survival_matrix(df)\n"
    )
    assert lint_adapter_ast(ok_asdict) == []
    assert lint_adapter_ast("from a4b import sdk\ndef load_dataset(d):\n    return d._secret, None\n")
    assert lint_adapter_ast("from a4b import sdk\ndef load_dataset(d):\n    return d.__class__, None\n")

    # F5 mutant killers in checker.py: matrix/samples disagreement, non-bool animal_ids_present, base_p=1
    reg = Registry.load(EXAMPLES_ROOT)
    base_manifest = {
        "schema_version": "0.1",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "dataset_id": "MUT_CHK",
        "taxon": "NCBITaxon:10090",
        "modality": "OBI:0002186",
        "declared_scale": "time_to_event",
        "unit_of_replication": "animal",
        "replicate_unit_evidence": "paper_text",
        "expected_sample_count": 6,
        "sources": [{"url": None, "local_name": "a.tsv", "sha256": "0" * 64, "bytes": 1}],
        "exclusions": [],
        "positive_controls": [],
        "parser": {"entrypoint": "parse.py:load_dataset"},
    }
    base_contrast = {
        "schema_version": "0.1",
        "contrast_id": "MUT_CHK.c1",
        "dataset_id": "MUT_CHK",
        "question_title": "Survival?",
        "variable": {"kind": "drug"},
        "variable_type": "survival",
        "group_column": "treatment",
        "case_value": "treated",
        "reference_value": "control",
        "unit_of_replication": "animal",
        "context": {"taxon": "NCBITaxon:10090"},
    }
    s6 = pd.DataFrame(
        {
            "sample_id": [f"S{i}" for i in range(1, 7)],
            "replicate_unit_id": [f"S{i}" for i in range(1, 7)],
            "treatment": ["treated"] * 3 + ["control"] * 3,
            "batch": ["b1", "b2", "b3", "b1", "b2", "b3"],
            "depth": [10.0, 20.0, 30.0, 15.0, 25.0, 35.0],
            "time": [2.0, 5.0, 8.0, 3.0, 6.0, 9.0],
            "event": [1, 1, 0, 1, 1, 0],
        }
    )
    m6 = survival_matrix(s6)
    res_bp, _ = check_dataset_tables(base_manifest, [base_contrast], s6, m6, reg)
    assert res_bp.passed, res_bp.hard_errors
    # With n_units=6 and p_m1 = 1 + 2(batch) + 1(depth) = 4, n_units > p_m1 + 1 (6 > 5), so NO insufficient_df flag
    assert not any("insufficient_df" in f for f in res_bp.soft_flags)

    m_disagree = m6.copy()
    m_disagree.iloc[0, 0] = 999.0
    res_dis, _ = check_dataset_tables(base_manifest, [base_contrast], s6, m_disagree, reg)
    assert not res_dis.passed and any("disagrees" in e for e in res_dis.hard_errors)

    s_str_ids = s6.assign(animal_ids_present=["false"] * 6)
    res_nonbool, _ = check_dataset_tables(base_manifest, [base_contrast], s_str_ids, m6, reg)
    assert not res_nonbool.passed and any("booleans only" in e for e in res_nonbool.hard_errors)

    # B3a: survival + two_group with matrix_df holding ONLY survival rows is refused loudly
    b3_rows = [
        {"sample_id": f"t{i}", "replicate_unit_id": f"t{i}", "treatment": "treated", "time": 10.0 + i, "event": i % 2}
        for i in range(5)
    ] + [
        {"sample_id": f"c{i}", "replicate_unit_id": f"c{i}", "treatment": "control", "time": 5.0 + i, "event": 1}
        for i in range(5)
    ]
    b3_samples = pd.DataFrame(b3_rows)
    root_b3a = tmp_path / "b3a_repo"
    ds_b3a = _make_survival_dataset(
        root_b3a,
        "B3A",
        "surv",
        "from a4b import sdk\ndef load_dataset(d):\n    s = sdk.read_tsv(d, 'animals.tsv')\n    return s, sdk.survival_matrix(s)\n",
        {"animals.tsv": b3_samples.to_csv(sep="\t", index=False)},
        expected_sample_count=len(b3_samples),
    )
    tg_doc = yaml.safe_load((ds_b3a / "contrasts" / "surv.yaml").read_text(encoding="utf-8"))
    tg_doc.update({"contrast_id": "B3A.tg", "variable_type": "two_group"})
    tg_doc.pop("outcome_feature_id", None)
    (ds_b3a / "contrasts" / "tg.yaml").write_text(yaml.safe_dump(tg_doc, sort_keys=False), encoding="utf-8")
    chk_b3a, _ = check_dataset_dir(ds_b3a, repo_root=root_b3a, execute_untrusted=True)
    assert not chk_b3a.passed and any("only survival rows" in e for e in chk_b3a.hard_errors)

    # B3b: survival + two_group when matrix_df holds survival rows PLUS phenotype rows excludes survival rows from two_group
    bw_row = pd.DataFrame(
        [[20.0 + i * 0.3 if r["treatment"] == "treated" else 25.0 + i * 0.3 for i, r in enumerate(b3_rows)]],
        index=pd.Index(["UNRESOLVED:body_weight_g"], name="feature_id"),
        columns=list(b3_samples["sample_id"]),
    )
    mixed_mat = pd.concat([survival_matrix(b3_samples), bw_row], axis=0)
    root_b3b = tmp_path / "b3b_repo"
    ds_b3b = _make_survival_dataset(
        root_b3b,
        "B3B",
        "surv",
        (
            "from a4b import sdk\n"
            "def load_dataset(d):\n"
            "    s = sdk.read_tsv(d, 'animals.tsv')\n"
            "    m = sdk.read_tsv(d, 'matrix.tsv').set_index('feature_id')\n"
            "    return s, m\n"
        ),
        {
            "animals.tsv": b3_samples.to_csv(sep="\t", index=False),
            "matrix.tsv": mixed_mat.reset_index().to_csv(sep="\t", index=False),
        },
        declared_scale="phenotype_measurements",
        expected_sample_count=len(b3_samples),
    )
    tg_b3b = {
        **tg_doc,
        "contrast_id": "B3B.tg",
        "dataset_id": "B3B",
        "author_model_spec": {"unit": "sample", "test": "welch_t"},
    }
    (ds_b3b / "contrasts" / "tg.yaml").write_text(yaml.safe_dump(tg_b3b, sort_keys=False), encoding="utf-8")
    out_b3b = tmp_path / "out_b3b"
    run_dataset_models(ds_b3b, out_dir=out_b3b, repo_root=root_b3b, execute_untrusted=True)
    tg_df = pd.read_parquet(out_b3b / "B3B.tg.parquet")
    assert set(tg_df["feature_id"]) == {"UNRESOLVED:body_weight_g"}
    surv_df = pd.read_parquet(out_b3b / "B3B.surv.parquet")
    assert set(surv_df["effect_metric"]) == {"log_HR"}

    # B4: disease_view treats effect_metric == 'log_HR' as not testable (never 'opposite direction')
    outcome_id = "OBA:VT0005372"
    rng_b4 = np.random.default_rng(5)
    lspan_rows = [
        {"sample_id": f"t{i}", "replicate_unit_id": f"t{i}", "treatment": "treated", "time": round(float(x), 2), "event": 1}
        for i, x in enumerate(rng_b4.exponential(30, 15))
    ] + [
        {"sample_id": f"c{i}", "replicate_unit_id": f"c{i}", "treatment": "control", "time": round(float(x), 2), "event": 1}
        for i, x in enumerate(rng_b4.exponential(8, 15))
    ]
    root_b4 = tmp_path / "b4_repo"
    ds_b4 = _make_survival_dataset(
        root_b4,
        "B4SPAN",
        "surv",
        "from a4b import sdk\ndef load_dataset(d):\n    s = sdk.read_tsv(d, 'animals.tsv')\n    return s, sdk.survival_matrix(s)\n",
        {"animals.tsv": pd.DataFrame(lspan_rows).to_csv(sep="\t", index=False)},
        expected_sample_count=30,
        contrast_overrides={"outcome_feature_id": outcome_id},
    )
    out_b4 = tmp_path / "out_b4"
    run_dataset_models(ds_b4, out_dir=out_b4, repo_root=root_b4, execute_untrusted=True)
    b4_pq = pd.read_parquet(out_b4 / "B4SPAN.surv.parquet")
    assert float(b4_pq.loc[b4_pq["model_id"] == "m1_replicate_adjusted", "effect"].iloc[0]) < 0.0
    claim = {"claim_id": "c1", "direction": "increase", "predicate": "increases", "object": {"id": outcome_id, "type": "phenotype"}}
    link = {"contrast_id": "B4SPAN.surv", "feature_id": outcome_id, "link_status": "direct", "link_type": "direct"}
    dv_res = classify_recomputed_link(claim, link, b4_pq, [], 1, reg=Registry.load(root_b4))
    assert dv_res["directional_label"] == "not testable"
    assert "log_HR" in (dv_res["not_testable_reason"] or "")

    # F3 & F4: dropping animal_ids_present column after expand_survival_event_table preserves caveat + padding metadata
    agg_f3 = pd.DataFrame(
        {
            "day": [2, 4, 6, 8, 2, 8],
            "treatment": ["treated"] * 4 + ["control"] * 2,
            "events": [1, 2, 1, 1, 1, 2],
            "censored": [0, 0, 0, 1, 0, 2],
        }
    )
    root_f3 = tmp_path / "f3_repo"
    ds_f3 = _make_survival_dataset(
        root_f3,
        "F3NOID",
        "surv",
        (
            "from a4b import sdk\n"
            "def load_dataset(d):\n"
            "    tbl = sdk.read_tsv(d, 'events.tsv')\n"
            "    s = sdk.expand_survival_event_table(\n"
            "        tbl, time_col='day', group_col='treatment',\n"
            "        group_totals={'treated': 7, 'control': 7}, censor_time=10,\n"
            "    )\n"
            "    s = s[['sample_id', 'replicate_unit_id', 'treatment', 'time', 'event']]\n"
            "    return s, sdk.survival_matrix(s)\n"
        ),
        {"events.tsv": agg_f3.to_csv(sep="\t", index=False)},
        expected_sample_count=14,
    )
    tables_f3 = tmp_path / "tables_f3"
    out_f3 = tmp_path / "out_f3"
    parse_dataset_to_tables(ds_f3, tables_f3, repo_root=root_f3, execute_untrusted=True)
    rec_f3 = run_models_from_tables(ds_f3, tables_f3, out_f3, hash_tables(tables_f3), repo_root=root_f3)
    meta_f3 = rec_f3["info"]["survival_contrasts"]["F3NOID.surv"]
    assert meta_f3["animal_ids_present"] is False
    assert meta_f3["padded_count"] == 3
    assert meta_f3["padded_by_group"] == {"treated": 1, "control": 2}
    assert meta_f3["censor_time"] == 10.0
    assert "individual_level_pairing_with_molecular_or_clinical_measurements" in meta_f3["unrecoverable_without_animal_ids"]
    assert any("survival_no_animal_ids" in f for f in rec_f3["soft_flags"])
