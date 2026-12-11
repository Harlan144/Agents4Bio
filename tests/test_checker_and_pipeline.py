"""Adversarial security, self-gating loophole, numerical accuracy, and null-calibration test suite."""

from __future__ import annotations

import hashlib
from pathlib import Path
import shutil
import sys
import tempfile
import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_ROOT = REPO_ROOT / "examples"
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.ast_guard import lint_adapter_ast
from a4b.checker import check_dataset_dir, check_paper_dir
from a4b.compiler import classify_model_comparison, compile_map, render_question_view
from a4b.grounding import check_stat_consistency, sentence_sha256
from a4b.models import _run_panel_model, run_dataset_models
from a4b.paper_check_v02 import check_entry as check_v02_entry
from a4b.registry import find_repo_root
from a4b.verify import generate_verification_pack, score_verification_submission


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_1_ast_probes_and_host_execution_gate() -> None:
    """Verify all direct pandas/numpy/sdk-leak AST probes fail AND default check-dataset never runs code."""
    probes = [
        "import os\ndef load_dataset(d): return None, None",
        "import subprocess\ndef load_dataset(d): return None, None",
        "from urllib import request\ndef load_dataset(d): return None, None",
        "def load_dataset(d):\n    return open('/etc/passwd'), None",
        "def load_dataset(d):\n    return ().__class__.__bases__[0].__subclasses__(), None",
        # Probes highlighted in adversarial review:
        "import pandas as pd\ndef load_dataset(d):\n    return pd.read_csv('/etc/passwd'), None",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.read_csv('https://evil.example/x.csv'), None",
        "from pandas import read_csv\ndef load_dataset(d):\n    return read_csv('/etc/passwd'), None",
        "import numpy as np\ndef load_dataset(d):\n    return np.loadtxt('/etc/passwd'), None",
        "from a4b.sdk import _pathlib\ndef load_dataset(d):\n    return _pathlib.Path('/etc/passwd'), None",
        "from a4b.sdk import Path\ndef load_dataset(d):\n    return Path('/etc/passwd'), None",
        "from a4b.sdk import peek_local_file\ndef load_dataset(d):\n    return peek_local_file('/etc/passwd'), None",
        "from a4b import checker\ndef load_dataset(d): return None, None",
        "def load_dataset(d):\n    return getattr(d, 'x'), None",
    ]
    for probe in probes:
        errs = lint_adapter_ast(probe)
        assert errs, f"AST hygiene failed to block probe:\n{probe}"

    clean = (DEMO_ROOT / "datasets" / "GSE_DEMO_01" / "parse.py").read_text(encoding="utf-8")
    assert lint_adapter_ast(clean) == []

    # Default check_dataset_dir (execute_untrusted=False) MUST NOT execute parse.py
    with tempfile.TemporaryDirectory() as tmp:
        cdir = Path(tmp) / "GSE_DEMO_01"
        shutil.copytree(DEMO_ROOT / "datasets" / "GSE_DEMO_01", cdir)
        (cdir / "parse.py").write_text(
            "from a4b import sdk\ndef load_dataset(input_dir):\n    raise RuntimeError('EXECUTED_ON_HOST')\n"
        )
        res_static, loaded = check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=False)
        assert res_static.passed and res_static.info["mode"] == "static_only" and loaded is None

        # And run_dataset_models must refuse host execution without explicit opt-in
        try:
            run_dataset_models(cdir, out_dir=Path(tmp) / "out", repo_root=DEMO_ROOT, execute_untrusted=False)
            raise AssertionError("Expected PermissionError when execute_untrusted=False")
        except PermissionError:
            pass


def test_2_self_gating_loopholes_closed() -> None:
    """Verify contributors cannot self-pass schemas, source_text, rubric_confirmed links, or public decoys."""
    v02_demo = DEMO_ROOT / "papers" / "PMC_DEMO" / "PMC0000001"
    v02_res = check_v02_entry(v02_demo, text_file=DEMO_ROOT / "trusted_corpus" / "PMC0000001.txt")
    assert v02_res["result"] == "passed" and v02_res["errors"] == [], v02_res

    demo_paper = REPO_ROOT / "tests" / "fixtures" / "kan144" / "v0_1_demo"
    res = check_paper_dir(demo_paper, repo_root=DEMO_ROOT)
    assert res.passed, f"Clean demo paper failed: {res.hard_errors}"

    # 2A: JSON Schema enforcement catches out-of-vocabulary predicate & extra unknown keys
    with tempfile.TemporaryDirectory() as tmp:
        pdir = Path(tmp) / "PMC0000001"
        shutil.copytree(demo_paper, pdir)
        cdoc = yaml.safe_load((pdir / "claims.yaml").read_text())
        cdoc["claims"][0]["predicate"] = "teleports_into"
        (pdir / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False))
        res_pred = check_paper_dir(pdir, repo_root=DEMO_ROOT)
        assert not res_pred.passed and any("SCHEMA[claims.yaml]" in e for e in res_pred.hard_errors)

    # 2B: Placing source_text.txt inside papers/ is Hard-Blocked, AND missing trusted_corpus text Hard-Blocks!
    with tempfile.TemporaryDirectory() as tmp:
        pdir = Path(tmp) / "PMC0000001"
        shutil.copytree(demo_paper, pdir)
        (pdir / "source_text.txt").write_text("Fake self-committed quote text.")
        res_self_txt = check_paper_dir(pdir, repo_root=DEMO_ROOT)
        assert not res_self_txt.passed and any("Disallowed file 'source_text.txt'" in e for e in res_self_txt.hard_errors)

        (pdir / "source_text.txt").unlink()
        empty_corpus = Path(tmp) / "empty_trusted_corpus"
        empty_corpus.mkdir()
        res_missing_txt = check_paper_dir(pdir, repo_root=DEMO_ROOT, trusted_text_dir=empty_corpus)
        assert not res_missing_txt.passed and any("Missing trusted reference text" in e for e in res_missing_txt.hard_errors)

    # 2C: Closed-access sentence_sha256 verification against trusted local copy
    with tempfile.TemporaryDirectory() as tmp:
        pdir = Path(tmp) / "PMC0000001"
        shutil.copytree(demo_paper, pdir)
        (pdir / "links.yaml").unlink()
        pdoc = yaml.safe_load((pdir / "paper.yaml").read_text())
        pdoc["access_status"] = "closed_access"
        (pdir / "paper.yaml").write_text(yaml.safe_dump(pdoc, sort_keys=False))
        assert not check_paper_dir(pdir, repo_root=DEMO_ROOT).passed

        cdoc = yaml.safe_load((pdir / "claims.yaml").read_text())
        for cl in cdoc["claims"]:
            q = cl["locator"].pop("quote")
            cl["locator"]["sentence_sha256"] = sentence_sha256(q)
            cl["locator"]["short_anchor"] = " ".join(q.split()[:5])
        (pdir / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False))
        res_ca = check_paper_dir(pdir, repo_root=DEMO_ROOT)
        assert res_ca.passed, f"Closed-access hash check failed: {res_ca.hard_errors}"

    # 2D: Contributors cannot self-confirm links or mark bulk RNA as exact match for sorted-cell Western claim!
    with tempfile.TemporaryDirectory() as tmp:
        pdir = Path(tmp) / "PMC0000001"
        shutil.copytree(demo_paper, pdir)
        ldoc = yaml.safe_load((pdir / "links.yaml").read_text())
        # Attempt to mark c03 (sorted hepatocyte Western) as rubric_confirmed / exact match against bulk RNA-seq
        ldoc["links"][2]["link_status"] = "rubric_confirmed"
        ldoc["links"][2]["context_match"] = "exact"
        ldoc["links"][2]["modality_match"] = "same"
        (pdir / "links.yaml").write_text(yaml.safe_dump(ldoc, sort_keys=False))
        res_bad_link = check_paper_dir(pdir, repo_root=DEMO_ROOT)
        assert not res_bad_link.passed
        assert len(res_bad_link.hard_errors) >= 3

    # 2E: Generating verification pack directly from already-public papers/ is blocked by default
    try:
        generate_verification_pack(v02_demo, repo_root=DEMO_ROOT, allow_public_demo=False)
        raise AssertionError("Expected PermissionError on public papers/ dir without staging")
    except PermissionError:
        pass

    with tempfile.TemporaryDirectory() as tmp:
        staged = Path(tmp) / "staging_sub_01"
        shutil.copytree(demo_paper, staged)
        bundle, key = generate_verification_pack(staged, seed=11, repo_root=DEMO_ROOT)
        perfect = [{"candidate_id": k, "status": "CONFIRMED" if v == "REAL" else "REJECTED_NOT_ASSERTED"} for k, v in key.items()]
        assert score_verification_submission(perfect, key)["passed"]

    # 2F: statcheck & GRIM consistency checks
    assert any("statcheck" in x for x in check_stat_consistency({"test": "t-test", "statistic": 1.05, "df": 10, "p": 0.001}))
    assert any("grim_inconsistency" in x for x in check_stat_consistency({"integer_scale": True, "mean": 3.45, "n": 7, "mean_decimals": 2}))


@pytest.mark.slow
def test_3_mandatory_controls_and_undeclared_replicates_caught() -> None:
    demo_ds = DEMO_ROOT / "datasets" / "GSE_DEMO_01"
    res_clean, _ = check_dataset_dir(demo_ds, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert res_clean.passed, f"Clean demo dataset failed: {res_clean.hard_errors}"

    # 3A: Swapped sex labels STILL blocked even when submitter deletes positive_controls from manifest.yaml!
    with tempfile.TemporaryDirectory() as tmp:
        cdir = Path(tmp) / "GSE_DEMO_01"
        shutil.copytree(demo_ds, cdir)
        s_path = cdir / "fixtures" / "sample_sheet.tsv"
        sdf = pd.read_csv(s_path, sep="\t")
        sdf["sex"] = sdf["sex"].map({"female": "male", "male": "female"})
        sdf.to_csv(s_path, sep="\t", index=False)

        man = yaml.safe_load((cdir / "manifest.yaml").read_text())
        man["positive_controls"] = []  # Submitter tries to opt out of controls!
        man["sources"][0]["sha256"] = _sha256(s_path)
        man["sources"][0]["bytes"] = len(s_path.read_bytes())
        (cdir / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False))

        res_sex, _ = check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=True)
        assert not res_sex.passed
        assert any("Mandatory sex-label check failed" in e for e in res_sex.hard_errors)

    # 3B: Two libraries per animal declared as N=20 independent animals — caught BOTH with stems AND disguised IDs!
    with tempfile.TemporaryDirectory() as tmp:
        cdir = Path(tmp) / "GSE_DEMO_01"
        shutil.copytree(demo_ds, cdir)
        s_path = cdir / "fixtures" / "sample_sheet.tsv"
        c_path = cdir / "fixtures" / "raw_counts.tsv"
        sdf = pd.read_csv(s_path, sep="\t")
        cdf = pd.read_csv(c_path, sep="\t")

        # Disguise sample IDs completely as Animal01..Animal20 so regex stems cannot help!
        rename_map = {old: f"Animal{i:02d}" for i, old in enumerate(sdf["sample_id"], start=1)}
        sdf["sample_id"] = sdf["sample_id"].map(rename_map)
        sdf["replicate_unit_id"] = sdf["sample_id"]  # Falsely claim N=20 independent mice!
        cdf = cdf.rename(columns=rename_map)

        sdf.to_csv(s_path, sep="\t", index=False)
        cdf.to_csv(c_path, sep="\t", index=False)
        man = yaml.safe_load((cdir / "manifest.yaml").read_text())
        man["sources"][0]["sha256"] = _sha256(s_path)
        man["sources"][0]["bytes"] = len(s_path.read_bytes())
        man["sources"][1]["sha256"] = _sha256(c_path)
        man["sources"][1]["bytes"] = len(c_path.read_bytes())
        (cdir / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False))

        res_clone, _ = check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=True)
        assert not res_clone.passed, "Expected Poisson dispersion clone detector to block disguised N=20 technical libraries"
        assert any("undeclared technical replicates" in e.lower() for e in res_clone.hard_errors)


@pytest.mark.slow
def test_4_numerical_fidelity_and_statistical_null_calibration() -> None:
    """Verify demo recovers exact encoded log2FCs (-1.35 Asns, 0.00 Alb) AND null FPR/FDR are calibrated."""
    assert classify_model_comparison(-0.84, 0.04, -0.81, 0.49) == "magnitude_preserved_precision_low"
    assert classify_model_comparison(-1.10, 0.15, -0.20, 0.16) == "magnitude_attenuated"

    with tempfile.TemporaryDirectory() as tmp:
        vdir = Path(tmp) / "vectors"
        db_file = Path(tmp) / "a4b.sqlite"
        run_dataset_models(DEMO_ROOT / "datasets" / "GSE_DEMO_01", out_dir=vdir, repo_root=DEMO_ROOT, execute_untrusted=True)
        obs = pq.read_table(vdir / "GSE_DEMO_01.rapa_vs_veh_liver.parquet").to_pandas()
        m1 = obs[obs["model_id"] == "m1_replicate_adjusted"].set_index("feature_id")

        # 4A: Pin exact numerical accuracy on demo genes (Ensembl GRCm39 verified IDs!)
        asns_beta = float(m1.loc["ENSMUSG00000029752", "effect"])   # True encoded = -1.35
        gdf15_beta = float(m1.loc["ENSMUSG00000038508", "effect"])  # True encoded = -1.10
        alb_beta = float(m1.loc["ENSMUSG00000029368", "effect"])    # True encoded = 0.00 (flat!)
        alb_q = float(m1.loc["ENSMUSG00000029368", "q_value"])

        assert -1.65 <= asns_beta <= -1.05, f"Asns m1 log2FC={asns_beta:.3f} missed encoded -1.35!"
        assert -1.45 <= gdf15_beta <= -0.80, f"Gdf15 m1 log2FC={gdf15_beta:.3f} missed encoded -1.10!"
        assert abs(alb_beta) < 0.20 and alb_q > 0.30, f"Flat Alb had spurious effect={alb_beta:.3f}, q={alb_q:.3f}!"

        # Compile strictly against DEMO_ROOT so contributor papers (e.g. claiming Fos) cannot leak into demo checks.
        assert find_repo_root(DEMO_ROOT) == DEMO_ROOT
        summary = compile_map(
            vdir,
            db_file,
            repo_root=DEMO_ROOT,
            include_examples=False,
            prior_overrides={"ENSMUSG00000021250": 0.48},
        )
        assert summary["n_papers"] == 1
        view_txt = render_question_view(db_file)
        assert "Alb " not in view_txt, "Flat Alb must NOT appear in unmentioned hits!"
        assert "Slc7a5" in view_txt and "UNMENTIONED_IN_SOURCE_PAPER" in view_txt
        assert "Fos" in view_txt and "GENERIC_RESPONDER_FLAGGED" in view_txt

        # Regression: an outer papers/ entry claiming Fos (ENSMUSG00000021250) stays isolated from DEMO_ROOT compile.
        iso_repo = Path(tmp) / "iso_repo"
        iso_examples = iso_repo / "examples"
        iso_repo.mkdir()
        iso_examples.mkdir()
        for shared_dir in ("concepts", "registry", "schema", "signatures"):
            (iso_repo / shared_dir).symlink_to(REPO_ROOT / shared_dir, target_is_directory=True)
            (iso_examples / shared_dir).symlink_to(REPO_ROOT / shared_dir, target_is_directory=True)
        for demo_dir in ("datasets", "papers"):
            (iso_examples / demo_dir).symlink_to(DEMO_ROOT / demo_dir, target_is_directory=True)

        fos_paper = iso_repo / "papers" / "PMC9999" / "PMC9999999"
        shutil.copytree(DEMO_ROOT / "papers" / "PMC_DEMO" / "PMC0000001", fos_paper)
        pdoc = yaml.safe_load((fos_paper / "paper.yaml").read_text(encoding="utf-8"))
        pdoc["paper_id"] = "PMC9999999"
        pdoc["pmcid"] = "PMC9999999"
        (fos_paper / "paper.yaml").write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
        edoc = yaml.safe_load((fos_paper / "experiments.yaml").read_text(encoding="utf-8"))
        edoc["paper_id"] = "PMC9999999"
        (fos_paper / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
        cdoc = yaml.safe_load((fos_paper / "claims.yaml").read_text(encoding="utf-8"))
        cdoc["paper_id"] = "PMC9999999"
        cdoc["claims"] = [
            {
                **cdoc["claims"][0],
                "claim_id": "c01",
                "object": {"kind": "rna", "id": "ENSMUSG00000021250", "label": "Fos"},
            }
        ]
        (fos_paper / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
        (fos_paper / "links.yaml").unlink(missing_ok=True)

        iso_db = Path(tmp) / "iso.sqlite"
        iso_summary = compile_map(
            vdir,
            iso_db,
            repo_root=iso_examples,
            include_examples=False,
            prior_overrides={"ENSMUSG00000021250": 0.48},
        )
        assert iso_summary["n_papers"] == 1
        assert "Fos" in render_question_view(iso_db) and "GENERIC_RESPONDER_FLAGGED" in render_question_view(iso_db)

        leaky_db = Path(tmp) / "leaky.sqlite"
        leaky_summary = compile_map(
            vdir,
            leaky_db,
            repo_root=iso_repo,
            include_examples=True,
            prior_overrides={"ENSMUSG00000021250": 0.48},
        )
        assert leaky_summary["n_papers"] == 2
        assert "GENERIC_RESPONDER_FLAGGED" not in render_question_view(leaky_db)

    # 4B: Monte Carlo Null Calibration under Strong Inter-Gene Correlation (rho = 0.65)!
    # Under naive per-gene Stouffer z-aggregation, rho=0.65 inflates alpha=0.05 Type-I error to ~28%!
    # Replicate-level composite linear modeling must keep empirical FPR near nominal 5% (<= 8.5% over 200 trials).
    rng = np.random.default_rng(99)
    sig_genes = ["ENSMUSG00000029752", "ENSMUSG00000038508", "ENSMUSG00000030827", "ENSMUSG00000040010"]
    other_genes = [f"NULL_GENE_{i:03d}" for i in range(96)]
    all_genes = sig_genes + other_genes
    meta = pd.DataFrame(
        {
            "sample_id": [f"S{i}" for i in range(10)],
            "treatment": ["case"] * 5 + ["ref"] * 5,
        }
    )

    sig_fp = 0
    total_fdr_discoveries = 0
    n_sims = 200
    cov_block = np.full((4, 4), 0.65)
    np.fill_diagonal(cov_block, 1.0)

    for _ in range(n_sims):
        # 4 strongly correlated signature genes (rho=0.65) + 96 independent null genes, ZERO true group difference!
        corr_part = rng.multivariate_normal(np.zeros(4), cov_block, size=10).T
        ind_part = rng.normal(0.0, 1.0, size=(96, 10))
        mat = np.vstack([corr_part, ind_part]) + 8.0
        expr_df = pd.DataFrame(mat, index=all_genes, columns=meta["sample_id"])
        res_df = _run_panel_model(
            expr_df, expr_df, meta, "null_sim", "m1_replicate_adjusted", "treatment", "case", "ref", [], "log2FC", REPO_ROOT
        )
        sig_p = float(res_df.loc[res_df["feature_id"] == "SIG:ATF4_TARGETS_V1", "p_value"].iloc[0])
        if sig_p < 0.05:
            sig_fp += 1
        mol_rows = res_df[res_df["feature_type"] == "molecular_or_trait"]
        if (mol_rows["q_value"] < 0.05).any():
            total_fdr_discoveries += 1

    sig_fpr = sig_fp / n_sims
    fdr_familywise = total_fdr_discoveries / n_sims
    assert sig_fpr <= 0.085, f"Correlated-gene signature Type-I error inflated: {sig_fpr:.3f} (expected ~0.05)"
    assert fdr_familywise <= 0.09, f"BH-FDR false discovery rate inflated on null 100-gene matrices: {fdr_familywise:.3f}"


if __name__ == "__main__":
    tests = [
        test_1_ast_probes_and_host_execution_gate,
        test_2_self_gating_loopholes_closed,
        test_3_mandatory_controls_and_undeclared_replicates_caught,
        test_4_numerical_fidelity_and_statistical_null_calibration,
    ]
    for fn in tests:
        fn()
        print(f"PASS: {fn.__name__}")
    print("\nAll adversarial, corruption, numerical fidelity, and null-calibration tests passed.")
