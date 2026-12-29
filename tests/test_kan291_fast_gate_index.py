"""Unit tests for fast gate corpus indexing (scoped confirmations, batched verdicts, multiprocessing)."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import subprocess
from typing import Any

import pytest
import yaml

from a4b import gate_index as gi_mod
from a4b import reviews as rev_mod
from a4b.confirmations import ConfirmationError, paper_confirmation_verdicts
from a4b.gate_index import CorpusIndex

from ot_synth_fixture import SYNTH_DISEASE, SYNTH_GENE_A
from test_kan291_incremental_gate_dryrun import _commit_paper, _make_v04_blobs

pytestmark = pytest.mark.usefixtures("no_network")


def _git(repo: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "GIT_AUTHOR_NAME": "Synth Tester",
        "GIT_AUTHOR_EMAIL": "synth-tester-local",
        "GIT_COMMITTER_NAME": "Synth Tester",
        "GIT_COMMITTER_EMAIL": "synth-tester-local",
    }
    proc = subprocess.run(["git", "-C", str(repo), *args], env=env, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo(tmp_path: Path, n_papers: int = 5) -> tuple[Path, list[Path]]:
    repo = tmp_path / "repo"
    (repo / "papers").mkdir(parents=True)
    (repo / "trusted_verifications").mkdir(parents=True)
    (repo / "schema").mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Synth Tester")
    _git(repo, "config", "user.email", "synth-tester-local")
    paper_dirs: list[Path] = []
    for i in range(n_papers):
        pid = f"PMC99100{i:02d}"
        blobs = _make_v04_blobs(
            pid,
            pmid=f"99100{i:02d}0",
            doi=f"10.1000/fastgi{i}",
            gene_id=SYNTH_GENE_A,
            gene_label="SYNTH_GENE_A",
            direction="increase",
            disease_id=SYNTH_DISEASE,
            dataset_id=f"GSE9910{i}",
        )
        rel = _commit_paper(repo, pid, blobs)
        paper_dirs.append(repo / rel)
    return repo, paper_dirs


def _dump_table_rows(db_path: Path, table: str) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(str(db_path))
    try:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
        order = ", ".join(cols)
        return conn.execute(f"SELECT {order} FROM {table} ORDER BY {order}").fetchall()
    finally:
        conn.close()


def test_paper_confirmation_verdicts_only_dirs_skips_glob_and_catches_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, paper_dirs = _init_repo(tmp_path, n_papers=3)
    papers_root = repo / "papers"
    p0, p1 = paper_dirs[0], paper_dirs[1]

    (p0 / "confirmations").mkdir()
    target = tmp_path / "outside_conf"
    target.mkdir()
    (p1 / "confirmations").symlink_to(target)

    orig_glob = Path.glob

    def _fail_root_glob(self: Path, pattern: str):
        if self == papers_root and "confirmations" in pattern:
            raise AssertionError(f"unexpected full-corpus glob on {self}: {pattern}")
        return orig_glob(self, pattern)

    monkeypatch.setattr(Path, "glob", _fail_root_glob)

    assert paper_confirmation_verdicts(papers_root, only_dirs={p0.resolve()}) == {}
    invalid: list[dict[str, str]] = []
    assert paper_confirmation_verdicts(papers_root, only_dirs={p1.resolve()}, invalid_confirmations=invalid) == {}
    assert len(invalid) == 1 and "symbolic link" in invalid[0]["reason"]

    with pytest.raises(ConfirmationError, match="symbolic link"):
        paper_confirmation_verdicts(papers_root, only_dirs={p1.resolve()})


def test_corpus_index_workers_parity_and_single_git_log(
    tmp_path: Path, synth_reg: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, paper_dirs = _init_repo(tmp_path, n_papers=6)

    for pdir in (paper_dirs[0], paper_dirs[1]):
        rdir = pdir / "reviews"
        rdir.mkdir()
        (rdir / "reviewer_a.yaml").write_text(
            yaml.safe_dump({"paper_id": pdir.name, "verdicts": []}, sort_keys=False),
            encoding="utf-8",
        )
    cdir = paper_dirs[2] / "confirmations"
    cdir.mkdir()
    (cdir / "reviewer_b.yaml").write_text(
        yaml.safe_dump({"paper_id": paper_dirs[2].name, "verdicts": []}, sort_keys=False),
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add empty reviews and confirmations")

    calls = {"review_file_changes": 0, "confirmations": 0}
    orig_rfc = rev_mod.review_file_changes
    orig_pcv = gi_mod.paper_confirmation_verdicts

    def _spy_rfc(where: Path):
        calls["review_file_changes"] += 1
        return orig_rfc(where)

    def _spy_pcv(*args: Any, **kwargs: Any):
        calls["confirmations"] += 1
        return orig_pcv(*args, **kwargs)

    monkeypatch.setattr(rev_mod, "review_file_changes", _spy_rfc)
    monkeypatch.setattr(gi_mod, "paper_confirmation_verdicts", _spy_pcv)

    db1 = tmp_path / "idx_w1.sqlite"
    db2 = tmp_path / "idx_w2.sqlite"
    idx1 = CorpusIndex.open_or_build(repo, synth_reg, index_path=db1, workers=1)
    idx1.close()
    assert calls["review_file_changes"] <= 1
    assert calls["confirmations"] == 1

    calls["review_file_changes"] = 0
    calls["confirmations"] = 0
    monkeypatch.setattr(gi_mod.Registry, "load", classmethod(lambda cls, _root: synth_reg))
    idx2 = CorpusIndex.open_or_build(repo, synth_reg, index_path=db2, workers=2)
    idx2.close()
    assert calls["review_file_changes"] <= 1
    assert calls["confirmations"] == 1

    conn = sqlite3.connect(str(db1))
    tables = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT IN ('meta', 'sqlite_sequence') ORDER BY name"
        ).fetchall()
    ]
    conn.close()
    assert "paper_folders" in tables and "paper_claim_rows" in tables
    for tbl in tables:
        assert _dump_table_rows(db1, tbl) == _dump_table_rows(db2, tbl), f"mismatch in {tbl}"
