"""KAN-209: smoke test for scripts/benchmark_scale.py (--n-papers 5)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "benchmark_scale.py"
OT_SLICE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import benchmark_scale  # noqa: E402


pytestmark = pytest.mark.usefixtures("no_network")

@pytest.mark.slow
def test_benchmark_scale_five_papers(tmp_path: Path) -> None:
    out_json = tmp_path / "bench_5.json"
    rc = benchmark_scale.main(
        [
            "--n-papers",
            "5",
            "--ot-dir",
            str(OT_SLICE),
            "--check-sample",
            "1",
            "--out-json",
            str(out_json),
        ]
    )
    assert rc == 0
    assert out_json.is_file()

    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["n_papers"] == 5
    assert data["generation"]["total_claims"] == 60
    assert data["generation"]["papers_dir_files"] == 15

    assert data["check_paper"]["cli_sample"]["n_checked"] == 1
    assert data["check_paper"]["cli_sample"]["mean_s_per_paper"] > 0
    assert data["check_paper"]["warm_full_corpus"]["n_checked"] == 5
    assert data["check_paper"]["warm_full_corpus"]["total_wall_s"] > 0

    exp = data["export_site_data"]
    assert exp["counts"]["excluded_entries"] == 0
    assert exp["counts"]["claims"] == 60
    assert exp["counts"]["edge"] > 0
    for key in ("claims_map.json", "points.json", "contributors.json", "index.json"):
        assert exp["file_sizes_bytes"][key] > 0

    web = data["web_build"]
    assert web["papers_rows_rendered"] == 5
    assert 0 < web["map_preview_links_rendered"] <= 200
    assert web["map_index_html_bytes"] > 0
    assert web["papers_index_html_bytes"] > 0
    assert web["total_dist_bytes"] > 0

    gc = data["git_clone"]
    assert gc["bare_repo_bytes"] > 0
    for variant in ("full", "blobless", "blobless_sparse"):
        assert gc[variant]["wall_s"] > 0
        assert gc[variant]["peak_rss_bytes"] > 0
        assert gc[variant]["git_dir_bytes"] > 0
    assert gc["full"]["worktree_files"] > gc["blobless_sparse"]["worktree_files"]


def test_benchmark_scale_cli_help() -> None:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "--n-papers" in proc.stdout
    assert "--out-json" in proc.stdout
