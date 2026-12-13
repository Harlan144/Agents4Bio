"""KAN-63: count normalization chosen by the data, recorded per contrast and checked against a second method.

Counts are negative binomial: gene means log-normal (median 150, log-sd 1.5, so about 7 to 3,000 counts for the
middle 95%), dispersion 0.05 + 1/mean, per-sample sequencing depth log-normal with sd 0.3 (about 0.55x to 1.8x).
Tolerances come from 20 seeds per scenario of the same simulation (see each test).
"""

from __future__ import annotations

import hashlib
import re
import shutil
import sqlite3
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import statsmodels.api as sm
import pytest
import yaml

from a4b.compiler import compile_map, render_question_view
from a4b.models import _contrast_normalization, _densest_effect, _fit_all_features, _normalize_for_contrast, _run_panel_model, run_dataset_models

DEMO_ROOT = Path(__file__).resolve().parents[1] / "examples"


def simulate_counts(seed: int, lfc: np.ndarray, base: np.ndarray | None = None, n_per_group: int = 5) -> tuple[pd.DataFrame, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    n_genes = len(lfc)
    if base is None:
        base = np.exp(rng.normal(np.log(150.0), 1.5, n_genes))
    depth = np.exp(rng.normal(0.0, 0.3, 2 * n_per_group))
    is_case = np.r_[np.ones(n_per_group), np.zeros(n_per_group)]
    mu = base[:, None] * depth[None, :] * 2.0 ** (lfc[:, None] * is_case[None, :])
    size = np.broadcast_to((1.0 / (0.05 + 1.0 / base))[:, None], mu.shape)
    counts = rng.negative_binomial(size, size / (size + mu))
    sample_ids = [f"S{i:02d}" for i in range(2 * n_per_group)]
    meta = pd.DataFrame({"sample_id": sample_ids, "group": np.where(is_case == 1, "case", "ref")})
    return pd.DataFrame(counts.astype(float), index=[f"G{i:05d}" for i in range(n_genes)], columns=sample_ids), meta


def fit_contrast(counts: pd.DataFrame, meta: pd.DataFrame) -> pd.DataFrame:
    with tempfile.TemporaryDirectory() as tmp:
        info = _contrast_normalization(counts, meta, "group", "case", "ref", "raw_counts")
        expr = _normalize_for_contrast(counts[list(meta["sample_id"])], "raw_counts", info)
        res = _run_panel_model(expr, counts, meta, "sim", "m1_replicate_adjusted", "group", "case", "ref", [], "log2FC", Path(tmp))
    return res.set_index("feature_id")


def lfc_some_changing(seed: int, n_genes: int, frac: float, both_directions: bool) -> np.ndarray:
    rng = np.random.default_rng(seed + 10_000)
    lfc = np.zeros(n_genes)
    idx = rng.choice(n_genes, int(frac * n_genes), replace=False)
    lfc[idx] = rng.uniform(0.8, 2.0, len(idx)) * (rng.choice([-1.0, 1.0], len(idx)) if both_directions else 1.0)
    return lfc


def single_value(res: pd.DataFrame, col: str) -> str:
    vals = res[col].unique()
    assert len(vals) == 1, f"{col} is not constant within the contrast: {vals}"
    return str(vals[0])


@pytest.mark.slow
def test_5000_genes_10pct_changing_recovers_effects() -> None:
    # Across 20 seeds: median recovered/true 0.975-1.007, median unchanged effect within +/-0.012 log2.
    # Tolerances (0.05 and 0.04) are 2x and 3x those spreads.
    lfc = lfc_some_changing(1, 5000, 0.10, both_directions=True)
    counts, meta = simulate_counts(1, lfc)
    res = fit_contrast(counts, meta)
    beta = res.loc[counts.index, "effect"].astype(float).to_numpy()
    changing = lfc != 0
    ratio = np.median(beta[changing] / lfc[changing])
    unchanged_centre = np.nanmedian(beta[~changing])
    print(f"10% changing: median recovered/true={ratio:.3f}, unchanged median={unchanged_centre:+.4f}, detail={single_value(res, 'normalization_detail')}")
    assert abs(ratio - 1.0) <= 0.05
    assert abs(unchanged_centre) <= 0.04
    assert single_value(res, "normalization_method") == "median_of_ratios"
    assert single_value(res, "normalization_flag") == "methods_agree"


def test_small_panel_not_absorbed_by_size_factors() -> None:
    # Negative control: fails on main, where median-of-ratios absorbs most of the effect (recovered/true about 0.3).
    # Six genes fall 1.0-1.5 log2 and carry 22% of the counts; four flat housekeeping-like genes carry the rest.
    # Library size is biased by log2(total_case / total_ref) of the true means, which the test computes and checks.
    base = np.array([400.0, 450.0, 380.0, 420.0, 350.0, 500.0, 3000.0, 2500.0, 1500.0, 2000.0])
    lfc = np.r_[-1.35, -1.10, -1.20, -1.00, -1.50, -1.30, 0.0, 0.0, 0.0, 0.0]
    counts, meta = simulate_counts(7, lfc, base=base)
    res = fit_contrast(counts, meta)
    beta = res.loc[counts.index, "effect"].astype(float).to_numpy()
    changing = lfc != 0
    ratio = float(np.mean(beta[changing] / lfc[changing]))
    composition_bias = float(np.log2(np.sum(base * 2.0**lfc) / np.sum(base)))
    err = float(np.mean(beta[changing] - (lfc[changing] - composition_bias)))
    print(f"small panel: mean recovered/true={ratio:.3f}, expected library-size bias={composition_bias:+.3f}, mean error vs biased truth={err:+.3f}")
    # Across 20 seeds: mean recovered/true 0.76-0.98 here and 0.27-0.51 on main's code; mean error vs
    # (truth - composition bias) -0.17 to +0.12.
    assert ratio >= 0.65, f"effects shrunk toward zero: mean recovered/true={ratio:.3f}"
    assert abs(err) <= 0.25
    assert single_value(res, "normalization_method") == "library_size"
    assert single_value(res, "normalization_flag") == "methods_disagree"


def check_one_way_shift(seed: int, frac_up: float) -> tuple[float, float, float, float]:
    """Emit-and-flag check for a one-direction shift; returns (reported mode, unchanged median, ratio, FPR)."""
    lfc = lfc_some_changing(seed, 5000, frac_up, both_directions=False)
    counts, meta = simulate_counts(seed, lfc)
    # 3,000 all-zero and 2,000 near-zero rows, as in a real count table: their effects of exactly 0 must not hide
    # the shift.
    rng = np.random.default_rng(seed)
    zeros = pd.DataFrame(0.0, index=[f"Z{i:04d}" for i in range(3000)], columns=counts.columns)
    sparse = pd.DataFrame(rng.poisson(1.0, (2000, counts.shape[1])).astype(float), index=[f"L{i:04d}" for i in range(2000)], columns=counts.columns)
    res = fit_contrast(pd.concat([counts, zeros, sparse]), meta)
    detail = single_value(res, "normalization_detail")
    print(f"{frac_up:.0%} up: detail={detail}")
    assert single_value(res, "normalization_method") == "median_of_ratios"
    assert single_value(res, "normalization_flag") == "large_one_way_shift"
    assert single_value(res.loc[counts.index], "model_status") == "estimable_normalization_uncertain"
    assert single_value(res.loc[zeros.index], "model_status") == "not_measured"
    assert not res.loc[zeros.index, "measured"].any()
    assert res.loc[zeros.index, "p_value"].isna().all() and res.loc[zeros.index, "q_value"].isna().all()
    modes = re.search(r"densest effect median_of_ratios ([-+.\d]+), library_size ([-+.\d]+)", detail)
    mor_mode, lib_mode = float(modes.group(1)), float(modes.group(2))
    assert abs(mor_mode) > 0.15 and abs(lib_mode) > 0.15 and abs(mor_mode) <= abs(lib_mode)
    assert "large one-way shift" in detail
    beta = res.loc[counts.index, "effect"].astype(float).to_numpy()
    p = res.loc[counts.index, "p_value"].astype(float).to_numpy()
    assert np.isfinite(beta).mean() > 0.99
    unchanged = lfc == 0
    changing = ~unchanged
    unchanged_centre = float(np.nanmedian(beta[unchanged]))
    ratio = float(np.median(beta[changing] / lfc[changing]))
    fpr = float(np.mean(p[unchanged & np.isfinite(p)] < 0.05))
    print(f"{frac_up:.0%} up: unchanged median={unchanged_centre:+.3f}, changing recovered/true={ratio:.3f}, unchanged p<0.05 rate={fpr:.3f}")
    assert unchanged_centre < -0.15 and abs(unchanged_centre - mor_mode) <= 0.10
    return mor_mode, unchanged_centre, ratio, fpr


@pytest.mark.slow
def test_one_way_25pct_up_is_emitted_and_flagged() -> None:
    # 20 seeds, 25% of genes up 0.8-2.0 log2, none down: densest effect -0.25 to -0.27 log2 under median-of-ratios
    # (library size about -0.44); unchanged genes centred at -0.25 to -0.27; changing genes recovered at 0.80-0.83
    # of truth; 15-17% of unchanged genes have p < 0.05 (two-sided OLS t-test, 3,750 unchanged genes per seed).
    check_one_way_shift(9, 0.25)


@pytest.mark.slow
def test_one_way_40pct_up_is_emitted_and_flagged() -> None:
    # 20 seeds, 40% up: densest effect -0.47 to -0.49 log2 (library size -0.68 to -0.78); unchanged genes centred at
    # -0.47 to -0.49; changing genes recovered at 0.63-0.66 of truth; 39-42% of unchanged genes have p < 0.05
    # (3,000 unchanged genes per seed).
    check_one_way_shift(3, 0.40)


@pytest.mark.slow
def test_asymmetric_40pct_up_in_low_genes_falls_back_to_library_size() -> None:
    # The same 40% up, but among the least expressed genes: they hold under 5% of the counts, so library size stays
    # within the 0.15 limit while median-of-ratios does not. The rule falls back to library size and flags the
    # disagreement. Across 20 seeds the unchanged genes still sat at -0.08 to -0.12 log2, so the bound is the
    # rule's own 0.15 limit.
    rng = np.random.default_rng(4)
    base = np.exp(rng.normal(np.log(150.0), 1.5, 5000))
    lfc = np.zeros(5000)
    low = np.argsort(base)[:2000]
    lfc[low] = rng.uniform(0.8, 2.0, len(low))
    counts, meta = simulate_counts(4, lfc, base=base)
    res = fit_contrast(counts, meta)
    beta = res.loc[counts.index, "effect"].astype(float).to_numpy()
    unchanged_centre = float(np.nanmedian(beta[lfc == 0]))
    print(f"40% up in low genes: unchanged median={unchanged_centre:+.3f}, detail={single_value(res, 'normalization_detail')}")
    assert single_value(res, "normalization_method") == "library_size"
    assert "fell back from median_of_ratios" in single_value(res, "normalization_detail")
    assert single_value(res, "normalization_flag") == "methods_disagree"
    assert abs(unchanged_centre) <= 0.15


@pytest.mark.slow
def test_null_5000_genes_false_positive_rate() -> None:
    # Binomial sd of the rate over ~5,000 genes is 0.003. Across 20 seeds the rate was 0.044-0.055; the bound
    # 0.035-0.065 leaves room for the correlation that shared size factors add between genes.
    counts, meta = simulate_counts(5, np.zeros(5000))
    res = fit_contrast(counts, meta)
    p = res.loc[counts.index, "p_value"].astype(float)
    p = p[p.notna()]
    fpr = float((p < 0.05).mean())
    print(f"null: two-sided OLS t-test p<0.05 in {fpr:.4f} of {len(p)} genes")
    assert 0.035 <= fpr <= 0.065
    assert single_value(res, "normalization_method") == "median_of_ratios"
    assert single_value(res, "normalization_flag") == "methods_agree"


def test_zero_total_sample_is_not_defensible() -> None:
    counts, meta = simulate_counts(6, np.zeros(20))
    counts["S03"] = 0.0
    res = fit_contrast(counts, meta)
    assert single_value(res, "normalization_method") == "not_defensible"
    assert single_value(res, "model_status") == "not_estimable_no_defensible_normalization"
    assert res["effect"].isna().all()


def test_single_feature_is_not_defensible() -> None:
    counts, meta = simulate_counts(6, np.r_[1.0])
    res = fit_contrast(counts, meta)
    assert single_value(res, "normalization_flag") == "no_defensible_method"
    assert res["effect"].isna().all()


def test_one_sample_per_group_is_not_compared() -> None:
    counts, meta = simulate_counts(8, np.zeros(3000), n_per_group=1)
    res = fit_contrast(counts, meta)
    assert single_value(res, "normalization_method") == "median_of_ratios"
    assert single_value(res, "normalization_flag") == "not_compared"
    assert single_value(res.loc[res["measured"]], "model_status") == "low_n_descriptive"
    assert (res.loc[~res["measured"], "model_status"] == "not_measured").all()
    assert res.loc[res["measured"], "effect"].notna().all()
    assert res["std_error"].isna().all()
    assert res["p_value"].isna().all() and res["q_value"].isna().all() and res["z_stat"].isna().all()


def test_demo_records_method_in_vectors() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        run_dataset_models(DEMO_ROOT / "datasets" / "GSE_DEMO_01", out_dir=tmp, repo_root=DEMO_ROOT, execute_untrusted=True)
        obs = pq.read_table(Path(tmp) / "GSE_DEMO_01.rapa_vs_veh_liver.parquet").to_pandas()
    assert set(obs["normalization_method"]) == {"library_size"}
    assert set(obs["normalization_flag"]) == {"methods_agree"}


@pytest.mark.slow
def test_compiler_leaves_uncertain_contrasts_out_of_priors(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "registry").symlink_to(Path(__file__).resolve().parents[1] / "registry", target_is_directory=True)
    vdir = tmp_path / "vectors"
    vdir.mkdir()
    for k in range(10):
        cid = f"DS{k}.c"
        cdir = root / "datasets" / f"DS{k}" / "contrasts"
        cdir.mkdir(parents=True)
        (cdir / "c.yaml").write_text(
            f"contrast_id: {cid}\ndataset_id: DS{k}\nquestion_title: q\nunit_of_replication: animal\n"
            f"modality: OBI:0001271\ncontext:\n  taxon: NCBITaxon:10090\n"
        )
        flagged = k < 4
        pd.DataFrame(
            {
                "contrast_id": cid,
                "model_id": "m1_replicate_adjusted",
                "model_status": "estimable_normalization_uncertain" if flagged else "estimable",
                "feature_id": ["GENE_X", "GENE_Y"],
                "q_value": [0.001 if flagged else 0.5, 0.5],
                "z_stat": [4.0 if flagged else 0.5, 0.5],
            }
        ).to_parquet(vdir / f"{cid}.parquet")

    def generic_x(db: Path) -> bool:
        conn = sqlite3.connect(db)
        try:
            obs = pd.read_sql_query("SELECT feature_id, is_generic_responder FROM observations", conn)
        finally:
            conn.close()
        return bool(obs.loc[obs["feature_id"] == "GENE_X", "is_generic_responder"].any())

    summary = compile_map(vdir, tmp_path / "flagged.sqlite", repo_root=root)
    assert summary["n_m1_rows_excluded_normalization_uncertain"] == 8
    assert not generic_x(tmp_path / "flagged.sqlite")

    # Control: the same hits in contrasts without the status make GENE_X a generic responder (4 of 10 contrasts).
    for f in vdir.glob("*.parquet"):
        df = pd.read_parquet(f)
        df["model_status"] = "estimable"
        df.to_parquet(f)
    summary = compile_map(vdir, tmp_path / "clean.sqlite", repo_root=root)
    assert summary["n_m1_rows_excluded_normalization_uncertain"] == 0
    assert generic_x(tmp_path / "clean.sqlite")


@pytest.mark.slow
def test_question_view_shows_status_and_withholds_hits(tmp_path: Path) -> None:
    vdir = tmp_path / "vectors"
    run_dataset_models(DEMO_ROOT / "datasets" / "GSE_DEMO_01", out_dir=vdir, repo_root=DEMO_ROOT, execute_untrusted=True)
    repo_root = DEMO_ROOT.parent
    compile_map(vdir, tmp_path / "clean.sqlite", repo_root=repo_root, include_examples=True)
    clean_view = render_question_view(tmp_path / "clean.sqlite")
    assert "UNMENTIONED_IN_SOURCE_PAPER" in clean_view and "estimable_normalization_uncertain" not in clean_view

    vec = vdir / "GSE_DEMO_01.rapa_vs_veh_liver.parquet"
    obs = pd.read_parquet(vec)
    estimable = obs["model_status"] == "estimable"
    obs.loc[estimable, "model_status"] = "estimable_normalization_uncertain"
    obs.loc[obs["model_id"] == "m2_composition_adjusted", "effect"] = np.nan
    obs.to_parquet(vec)
    summary = compile_map(vdir, tmp_path / "flagged.sqlite", repo_root=repo_root, include_examples=True)
    assert summary["n_m1_rows_excluded_normalization_uncertain"] == int((estimable & (obs["model_id"] == "m1_replicate_adjusted")).sum())
    view = render_question_view(tmp_path / "flagged.sqlite")
    print(view)
    assert "m1=" in view and "[estimable_normalization_uncertain]" in view.split("3. MEASURED")[0]
    assert "UNMENTIONED_IN_SOURCE_PAPER" not in view and "GENERIC_RESPONDER_FLAGGED" not in view
    assert "hits withheld" in view
    assert "estimable_normalization_uncertain [estimable_normalization_uncertain]" not in view


SYN_PARSE = """from a4b import sdk


def load_dataset(input_dir):
    samples_df = sdk.read_tsv(input_dir, "samples.tsv")
    counts = sdk.read_tsv(input_dir, "counts.tsv")
    return samples_df, counts.set_index("feature_id")
"""


def run_synthetic_dataset(tmp: Path, counts: pd.DataFrame, samples: pd.DataFrame, contrast: dict) -> pd.DataFrame:
    """Run a synthetic count matrix through run_dataset_models, using the demo's manifest and contrast as templates."""
    demo = DEMO_ROOT / "datasets" / "GSE_DEMO_01"
    ds = tmp / "SYN_01"
    shutil.copytree(demo, ds)
    (ds / "parse.py").write_text(SYN_PARSE)
    shutil.rmtree(ds / "fixtures")
    (ds / "fixtures").mkdir()
    samples.to_csv(ds / "fixtures" / "samples.tsv", sep="\t", index=False)
    counts.rename_axis("feature_id").reset_index().to_csv(ds / "fixtures" / "counts.tsv", sep="\t", index=False)
    man = yaml.safe_load((ds / "manifest.yaml").read_text())
    man.update({"dataset_id": "SYN_01", "expected_sample_count": len(samples), "positive_controls": []})
    man["sources"] = [
        {"url": None, "local_name": n, "sha256": hashlib.sha256((ds / "fixtures" / n).read_bytes()).hexdigest(), "bytes": (ds / "fixtures" / n).stat().st_size}
        for n in ("samples.tsv", "counts.tsv")
    ]
    (ds / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False))
    cdoc = yaml.safe_load((demo / "contrasts" / "rapa_vs_veh_liver.yaml").read_text())
    for key in ("donor_pool_id", "shared_control_group_id", "composition_marker_column"):
        cdoc.pop(key)
    cdoc.update({"contrast_id": "SYN_01.c", "dataset_id": "SYN_01", **contrast})
    for f in (ds / "contrasts").glob("*.yaml"):
        f.unlink()
    (ds / "contrasts" / "c.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False))
    run_dataset_models(ds, tmp / "out", repo_root=DEMO_ROOT.parent, execute_untrusted=True)
    return pd.read_parquet(tmp / "out" / "SYN_01.c.parquet")


def nb_counts(rng: np.random.Generator, base: np.ndarray, depth: np.ndarray, lfc: np.ndarray, is_case: np.ndarray) -> np.ndarray:
    mu = base[:, None] * depth[None, :] * 2.0 ** (lfc[:, None] * is_case[None, :])
    size = np.broadcast_to((1.0 / (0.05 + 1.0 / base))[:, None], mu.shape)
    return rng.negative_binomial(size, size / (size + mu)).astype(float)


def test_no_differential_signal_gives_a_result() -> None:
    # Checker bug 1: identical arms, or arms that differ only by depth, gave constant effects and gaussian_kde
    # raised LinAlgError (singular covariance).
    assert _densest_effect(pd.Series(np.zeros(1200))) == 0.0
    column = np.random.default_rng(1).poisson(200, (1200, 1)).astype(float) + 1
    meta = pd.DataFrame({"sample_id": [f"S{i}" for i in range(10)], "group": ["case"] * 5 + ["ref"] * 5})
    for depths in ([1.0] * 10, [1, 2, 1, 2, 1, 1.5, 1, 1.5, 1, 1.5]):
        counts = pd.DataFrame(column * np.array(depths)[None, :], index=[f"G{i:05d}" for i in range(1200)], columns=meta["sample_id"])
        res = fit_contrast(counts, meta)
        assert single_value(res, "normalization_method") == "median_of_ratios"
        assert single_value(res, "normalization_flag") == "methods_agree"
        assert np.nanmax(np.abs(res["effect"].astype(float))) < 1e-6


@pytest.mark.slow
def test_m2_marker_comes_from_the_contrast_normalization(tmp_path: Path) -> None:
    # Checker bug 2: the composition marker was median-of-ratios-normalised while Y fell back to library size, so the
    # marker regressed on itself gave beta 0.313 instead of 0.
    rng = np.random.default_rng(4)
    base = np.exp(rng.normal(np.log(150.0), 1.5, 5000))
    lfc = np.zeros(5000)
    low = np.argsort(base)[:2000]
    lfc[low] = rng.uniform(0.8, 2.0, len(low))
    ids = [f"S{i:02d}" for i in range(10)]
    counts = pd.DataFrame(nb_counts(rng, base, np.exp(rng.normal(0.0, 0.3, 10)), lfc, np.r_[np.ones(5), np.zeros(5)]), index=[f"G{i:05d}" for i in range(5000)], columns=ids)
    samples = pd.DataFrame({"sample_id": ids, "replicate_unit_id": ids, "treatment": ["rapamycin"] * 5 + ["vehicle"] * 5})
    obs = run_synthetic_dataset(tmp_path, counts, samples, {"composition_marker_column": "G00000"})
    m1 = obs[obs["model_id"] == "m1_replicate_adjusted"].set_index("feature_id")
    m2 = obs[obs["model_id"] == "m2_composition_adjusted"].set_index("feature_id")
    assert m2.loc["G00000", "model_status"] == "not_estimable_adjusted_marker"
    assert np.isnan(m2.loc["G00000", "effect"]) and np.isnan(m2.loc["G00000", "q_value"])
    from a4b.models import _normalize_counts
    expr_lib = _normalize_counts(counts, "library_size")
    X_lib = np.column_stack([np.ones(10), np.r_[np.ones(5), np.zeros(5)], expr_lib.loc["G00000"].to_numpy()])
    fit_lib = sm.OLS(expr_lib.loc["G00001"].to_numpy(), X_lib).fit()
    assert float(m2.loc["G00001", "effect"]) == pytest.approx(float(fit_lib.params[1]), rel=1e-5, abs=1e-5)
    assert set(obs["normalization_method"]) == {"library_size"}


def test_one_method_for_m0_m1_m2(tmp_path: Path) -> None:
    # Checker bug 3: zeros in single technical samples left 900 always-non-zero features at sample level (library
    # size for m0) but 1,100 after summing replicates (median-of-ratios for m1 and m2).
    rng = np.random.default_rng(3)
    base = np.exp(rng.normal(np.log(300.0), 0.8, 1100)) + 20
    ids = [f"U{u:02d}_{k}" for u in range(10) for k in (1, 2)]
    c = nb_counts(rng, base, np.exp(rng.normal(0, 0.2, 20)), np.zeros(1100), np.r_[np.ones(10), np.zeros(10)])
    for g in range(200):
        c[g, rng.integers(0, 20)] = 0.0
    counts = pd.DataFrame(c, index=[f"G{i:05d}" for i in range(1100)], columns=ids)
    samples = pd.DataFrame({"sample_id": ids, "replicate_unit_id": [s.split("_")[0] for s in ids], "treatment": ["rapamycin"] * 10 + ["vehicle"] * 10})
    obs = run_synthetic_dataset(tmp_path, counts, samples, {"author_model_spec": {"unit": "sample", "test": "ols_log1p"}})
    methods = obs.groupby("model_id")["normalization_method"].unique().to_dict()
    print(f"methods by model: {methods}")
    assert set(obs["normalization_method"]) == {"median_of_ratios"}
    assert np.isfinite(obs.loc[obs["model_id"] == "m0_author", "effect"]).all()


def test_other_arm_does_not_contaminate_the_contrast(tmp_path: Path) -> None:
    # Checker bug 4: one zero-count sample in an unrelated third arm made an arm_a vs arm_b contrast not defensible.
    rng = np.random.default_rng(5)
    base = np.exp(rng.normal(np.log(300.0), 0.8, 1200)) + 20
    ids = [f"S{i:02d}" for i in range(12)]
    c = nb_counts(rng, base, np.exp(rng.normal(0, 0.2, 12)), np.zeros(1200), np.zeros(12))
    c[:, 11] = 0.0
    counts = pd.DataFrame(c, index=[f"G{i:05d}" for i in range(1200)], columns=ids)
    samples = pd.DataFrame({"sample_id": ids, "replicate_unit_id": ids, "treatment": ["arm_a"] * 5 + ["arm_b"] * 5 + ["arm_c"] * 2})
    obs = run_synthetic_dataset(tmp_path, counts, samples, {"case_value": "arm_a", "reference_value": "arm_b"})
    m1 = obs[obs["model_id"] == "m1_replicate_adjusted"]
    print(f"arm_a vs arm_b: method={single_value(m1, 'normalization_method')}, finite effects={int(np.isfinite(m1['effect']).sum())} of {len(m1)}")
    assert single_value(m1, "normalization_method") == "median_of_ratios"
    assert np.isfinite(m1["effect"]).all()


def test_batch_ols_matches_statsmodels_with_large_offset_covariate() -> None:
    # Checker weakness 5: inverting X'X squared the condition number; with a 1e7 + arange(10) covariate the
    # batch fit was off by 0.019 in beta and 0.0085 in p.
    rng = np.random.default_rng(0)
    X = np.column_stack([np.ones(10), np.r_[np.ones(5), np.zeros(5)], 1e7 + np.arange(10.0)])
    Y = rng.normal(5, 1, (200, 10))
    cols = [f"s{i}" for i in range(10)]
    got = _fit_all_features(pd.DataFrame(Y, columns=cols), cols, X)
    ref = np.array([[r.params[1], r.bse[1], r.pvalues[1]] for r in (sm.OLS(y, X).fit() for y in Y)])
    assert np.allclose(got.to_numpy(), ref, rtol=1e-8, atol=1e-10)
