# Survival Adapters (`variable_type: survival`)

This defines the dataset adapter contract, validation gates, and statistical models for `variable_type: survival` contrasts (`schema/v0.1/contrast.schema.json`, `schema/v0.1/dataset_manifest.schema.json`, `src/a4b/sdk.py`, `src/a4b/checker.py`, `src/a4b/models.py`).

## Manifest and Contrast Fields

- `manifest.yaml`: use `declared_scale: time_to_event` (or `phenotype_measurements` when survival shares a cohort with other organismal measurements).
- `contrasts/<name>.yaml`: set `variable_type: survival`. Optional fields:
  - `time_column` (default `"time"`), `event_column` (default `"event"`), `time_unit` (e.g. `"day"`, `"week"`).
  - `animal_ids_present` (`true` when per-animal IDs exist; `false` when expanded from an aggregate event table without animal IDs).
  - `ties` (`"breslow"` default, or `"efron"`).
  - `outcome_feature_id` (default `"survival"`, or a canonical outcome ID such as `UPHENO:0001001`).
  - `author_model_spec.test`: `"cox_ph"`, `"log_rank"`, or `"kaplan_meier"`.

## Adapter Return Contract (`load_dataset(input_dir)`)

`load_dataset` returns `(samples_df, matrix_df)`:

1. **Per-animal / per-unit data (animal IDs present):**
   - `samples_df` has one row per animal/unit with `sample_id`, `replicate_unit_id`, `<group_column>`, `time` (non-negative finite float), `event` (binary integer `0` = censored, `1` = event), and any per-animal covariates (such as `sex`, `batch`).
   - `matrix_df` has columns matching `samples_df["sample_id"]` and either the 2 survival rows (`sdk.survival_matrix(samples_df)`) or additional numeric phenotype/molecular features measured on the same units (survival `time`/`event` rows are excluded when running non-survival contrasts).

2. **Event-coded aggregate tables (animal IDs absent):**
   - Many Source Data workbooks list only `(day/time, events, censored)` per group without animal IDs.
   - Use `sdk.expand_survival_event_table(...)` in `parse.py` and pass the result to `sdk.survival_matrix(samples_df)`:
     - Long tables: `time_col`, `group_col`, `events_col`, `censored_col` (defaults to `"censored"` and raises if absent unless `censored_col=None` is passed explicitly).
     - Wide tables: `group_columns={group_label: events_col | (events_col, censored_col)}`.
     - Optional `group_totals={group_label: total_n}` and `censor_time` to censor remaining survivors at end of follow-up (`censor_time` must be `>=` the latest observed time in any padded group).
   - The helper expands rows deterministically (`animal_ids_present=False`), and fails loudly on negative/non-finite times, malformed counts, empty/single-group tables, or all-censored tables (`total_events == 0`).

## What Cannot Be Recovered Without Animal IDs

When `animal_ids_present` is `false` (or set by `sdk.expand_survival_event_table`), `checker.py` emits a `design_note[<contrast_id>]: survival_no_animal_ids` flag and records `unrecoverable_without_animal_ids` in `receipt.json` (`info.survival_contrasts`):

- Individual-level pairing or correlation with other molecular or clinical measurements (for example, correlating survival time with body weight or liver proteomics in the same mouse).
- Cross-panel per-animal covariate adjustment (`m1_replicate_adjusted` and `m2_composition_adjusted` cannot adjust for animal-level covariates that are absent from an aggregate survival table).

## Statistical Models (`src/a4b/models.py`)

For each survival contrast, the trusted Stage-2 harness computes:

- **Kaplan-Meier summaries (`SurvfuncRight`)**: per-arm `n_treated`, `n_control`, `events_treated`, `events_control`, `median_treated`, `median_control`, and restricted mean survival time (`rmst_treated`, `rmst_control`, `rmst_tau`).
- **Two-sided log-rank test (`survdiff`)**: exact chi-square statistic (`logrank_stat`) and two-sided p-value (`logrank_p_value`).
- **Cox Proportional Hazards (`PHReg`)**: reports `effect = log_HR` (`effect_metric = "log_HR"`), `std_error`, two-sided Wald `p_value`, 95% CI (`ci_low`, `ci_high`), `test_name`, and Breslow or Efron tie handling.
- **Degenerate and small-sample cases**: if either arm has 0 events, both arms have 0 events, the design is collinear, or Cox PH exhibits separation or fails to converge, `model_status` is set to `not_estimable_*` with `NaN` hazard-ratio estimates rather than `inf` or invalid finite numbers; when `n < 3` per arm, `model_status` is `low_n_descriptive`.
