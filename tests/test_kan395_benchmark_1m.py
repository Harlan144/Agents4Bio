"""Unit tests for `scripts/benchmark_1m_incremental.py` (KAN-395 Track A)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "benchmark_1m_incremental.py"


def _load_bench():
    spec = importlib.util.spec_from_file_location("benchmark_1m_incremental", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["benchmark_1m_incremental"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_arg_validation_rejects_invalid_inputs(tmp_path: Path) -> None:
    bench = _load_bench()
    with pytest.raises(ValueError, match="must provide"):
        bench.main([])
    with pytest.raises(ValueError, match="--batch-size"):
        bench.main(["--synthetic-scales", "10,20", "--batch-size", "0"])
    with pytest.raises(ValueError, match="--repeats"):
        bench.main(["--synthetic-scales", "10,20", "--repeats", "-1"])
    with pytest.raises(ValueError, match="--claims-per-paper"):
        bench.main(["--synthetic-scales", "10,20", "--claims-per-paper", "0"])
    with pytest.raises(ValueError, match="non-integer"):
        bench.main(["--synthetic-scales", "10,abc"])
    with pytest.raises(ValueError, match="scale must be > 0"):
        bench.main(["--synthetic-scales", "0,20"])
    with pytest.raises(ValueError, match="duplicate"):
        bench.main(["--synthetic-scales", "10,10"])
    with pytest.raises(FileNotFoundError, match="--corpus-root"):
        bench.main(["--corpus-root", str(tmp_path / "missing")])


def test_symlink_refusal(tmp_path: Path) -> None:
    bench = _load_bench()
    real_dir = tmp_path / "real_corpus"
    real_dir.mkdir()
    link_dir = tmp_path / "link_corpus"
    link_dir.symlink_to(real_dir)
    with pytest.raises(ValueError, match="symlink"):
        bench.main(["--corpus-root", str(link_dir)])

    real_out = tmp_path / "real_out.json"
    real_out.write_text("{}", encoding="utf-8")
    link_out = tmp_path / "link_out.json"
    link_out.symlink_to(real_out)
    with pytest.raises(ValueError, match="symlink"):
        bench.main(["--synthetic-scales", "10,20", "--output", str(link_out)])


def test_projection_math_exact_linear_and_log_linear() -> None:
    bench = _load_bench()
    fake = [
        {
            "corpus_papers": 1_000,
            "db_size_bytes": 1_000_000,
            "fts_db_size_bytes": 200_000,
            "total_store_bytes": 1_200_000,
            "peak_rss_bytes": 50_000_000,
            "total_batch_ms": {"median_ms": 100.0, "p95_ms": 120.0},
            "steps": {s: {"median_ms": 20.0, "p95_ms": 24.0} for s in bench.STEP_NAMES},
        },
        {
            "corpus_papers": 10_000,
            "db_size_bytes": 10_000_000,
            "fts_db_size_bytes": 2_000_000,
            "total_store_bytes": 12_000_000,
            "peak_rss_bytes": 140_000_000,
            "total_batch_ms": {"median_ms": 110.0, "p95_ms": 135.0},
            "steps": {s: {"median_ms": 22.0, "p95_ms": 27.0} for s in bench.STEP_NAMES},
        },
    ]
    proj = bench.compute_projections(fake, target_scale=1_000_000)
    assert proj["source_scales"] == [1_000, 10_000]
    assert proj["target_papers"] == 1_000_000
    assert proj["linear"]["db_size_bytes"]["r_squared"] == 1.0
    assert proj["linear"]["db_size_bytes"]["at_1m"] == pytest.approx(1_000_000_000.0)
    # log10(1k)=3, log10(10k)=4, log10(1M)=6 -> slope 10 ms/decade -> 130 ms at 1M
    assert proj["log_linear"]["total_batch_median_ms"]["slope"] == pytest.approx(10.0)
    assert proj["log_linear"]["total_batch_median_ms"]["at_1m"] == pytest.approx(130.0)
    assert proj["log_linear"]["parse_validate_yaml_median_ms"]["at_1m"] == pytest.approx(26.0)


def test_small_two_scale_synthetic_run_and_schema(tmp_path: Path) -> None:
    bench = _load_bench()
    out_json = tmp_path / "bench_out.json"
    rc = bench.main(
        [
            "--synthetic-scales",
            "20,60",
            "--batch-size",
            "3",
            "--repeats",
            "2",
            "--claims-per-paper",
            "6",
            "--output",
            str(out_json),
        ]
    )
    assert rc == 0
    assert out_json.is_file()
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["schema_version"] == 1
    assert data["batch_size"] == 3
    assert data["repeats"] == 2
    assert data["real_corpus"] is None
    assert data["budget_ms"] == 300_000.0

    scales = data["synthetic_scales"]
    assert len(scales) == 2
    assert [s["corpus_papers"] for s in scales] == [20, 60]
    for entry in scales:
        assert entry["db_size_bytes"] > 0
        assert entry["fts_db_size_bytes"] > 0
        assert entry["total_store_bytes"] == entry["db_size_bytes"] + entry["fts_db_size_bytes"]
        assert entry["peak_rss_bytes"] > 0
        assert entry["total_claims"] >= entry["corpus_papers"] * 6
        assert entry["total_batch_ms"]["median_ms"] > 0
        assert entry["total_batch_ms"]["p95_ms"] >= entry["total_batch_ms"]["median_ms"]
        for step_name in bench.STEP_NAMES:
            step = entry["steps"][step_name]
            assert step["median_ms"] >= 0
            assert step["p95_ms"] >= step["median_ms"]
            assert len(step["samples_ms"]) == 2
        assert entry["touched"]["claims_in_batch"] == 18

    proj = data["projections"]
    assert proj is not None
    assert proj["source_scales"] == [20, 60]
    assert "db_size_bytes" in proj["linear"]
    assert "total_batch_median_ms" in proj["log_linear"]


def test_real_corpus_mode_mini_fixture(tmp_path: Path) -> None:
    bench = _load_bench()
    corpus_root = tmp_path / "corpus"
    for i in range(1, 6):
        pid = f"PMC100000{i}"
        pdir = corpus_root / "papers" / "PMC1000" / pid
        pdir.mkdir(parents=True)
        (pdir / "paper.yaml").write_text(
            f"schema_version: '0.4'\npaper_id: {pid}\npmcid: {pid}\n"
            f"title: Test paper {i}\nyear: 2024\naccess_status: open_access_reuse\n",
            encoding="utf-8",
        )
        (pdir / "experiments.yaml").write_text(
            f"schema_version: '0.4'\npaper_id: {pid}\ncontexts:\n"
            f"  - context_id: ctx1\n    tissue: UBERON:0002107\n",
            encoding="utf-8",
        )
        (pdir / "claims.yaml").write_text(
            f"schema_version: '0.4'\npaper_id: {pid}\nclaims:\n"
            f"  - claim_id: {pid}.c01\n"
            f"    claim_kind: biological\n"
            f"    subject:\n      kind: gene\n      id: ENSG00000141510\n      label: TP53\n"
            f"    predicate: increases\n"
            f"    object:\n      kind: disease\n      id: MONDO:0004992\n      label: cancer\n"
            f"    direction: increase\n"
            f"    context_id: ctx1\n"
            f"    significance: significant\n",
            encoding="utf-8",
        )
    out_json = tmp_path / "real_out.json"
    rc = bench.main(
        [
            "--corpus-root",
            str(corpus_root),
            "--batch-size",
            "2",
            "--repeats",
            "2",
            "--output",
            str(out_json),
        ]
    )
    assert rc == 0
    data = json.loads(out_json.read_text(encoding="utf-8"))
    rc_data = data["real_corpus"]
    assert rc_data is not None
    assert rc_data["base_papers"] == 3
    assert len(rc_data["batch_paper_ids"]) == 2
    assert rc_data["total_claims"] == 5
    assert rc_data["total_edges"] == 1
    assert rc_data["touched"]["claims_in_batch"] == 2

