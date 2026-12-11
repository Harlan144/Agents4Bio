"""KAN-75: the synthetic demo lives under examples/ and stays out of a default compile."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.cli import main
from a4b.compiler import compile_map
from a4b.models import run_dataset_models

DEMO_MARKERS = ("GSE_DEMO", "PMC_DEMO", "PMC0000001")
DEMO_CONTRAST = "GSE_DEMO_01.rapa_vs_veh_liver"
CONTENT_TABLES = ("papers", "claims", "contrasts", "links")


@pytest.fixture(scope="module")
def demo_vectors(tmp_path_factory: pytest.TempPathFactory) -> Path:
    vdir = tmp_path_factory.mktemp("demo_vectors")
    run_dataset_models(REPO_ROOT / "examples" / "datasets" / "GSE_DEMO_01", out_dir=vdir, execute_untrusted=True)
    return vdir


def _demo_rows(db_path: Path) -> dict[str, int]:
    """Rows per table in which any cell mentions the demo."""
    conn = sqlite3.connect(db_path)
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {
            t: sum(any(m in str(cell) for cell in row for m in DEMO_MARKERS) for row in conn.execute(f'SELECT * FROM "{t}"'))
            for t in tables
        }
    finally:
        conn.close()


def test_demo_is_absent_from_real_trees() -> None:
    for tree in ("papers", "datasets", "trusted_corpus", "trusted_verifications"):
        hits = [p for p in (REPO_ROOT / tree).rglob("*") if any(m in p.name for m in DEMO_MARKERS)]
        assert hits == [], f"Demo files left in {tree}/: {hits}"


@pytest.mark.slow
def test_default_compile_contains_no_demo_records(tmp_path: Path) -> None:
    empty_vectors = tmp_path / "vectors"
    empty_vectors.mkdir()
    db = tmp_path / "a4b.sqlite"
    compile_map(empty_vectors, db, repo_root=REPO_ROOT)
    found = _demo_rows(db)
    assert set(CONTENT_TABLES) <= set(found), f"Missing tables: {set(CONTENT_TABLES) - set(found)}"
    assert all(n == 0 for n in found.values()), f"Demo records in default compile: {found}"


def test_default_compile_rejects_demo_vectors(demo_vectors: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=DEMO_CONTRAST):
        compile_map(demo_vectors, tmp_path / "a4b.sqlite", repo_root=REPO_ROOT)


@pytest.mark.slow
def test_include_examples_compiles_the_demo(demo_vectors: Path, tmp_path: Path) -> None:
    db = tmp_path / "a4b.sqlite"
    compile_map(demo_vectors, db, repo_root=REPO_ROOT, include_examples=True)
    found = _demo_rows(db)
    assert {t: found[t] for t in CONTENT_TABLES} == {"papers": 1, "claims": 3, "contrasts": 1, "links": 3}
    assert found["observations"] == 135


@pytest.mark.slow
def test_cli_compile_needs_the_flag_for_demo_vectors(
    demo_vectors: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(REPO_ROOT)
    db = tmp_path / "a4b.sqlite"
    base = ["compile", "--vectors-dir", str(demo_vectors), "--out-db", str(db)]
    with pytest.raises(ValueError, match=DEMO_CONTRAST):
        main(base)
    assert main([*base, "--include-examples"]) == 0
    assert _demo_rows(db)["papers"] == 1
