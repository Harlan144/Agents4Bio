"""KAN-231: two listed diseases materialise into one views file, export, render on the site and pass the gate dry run."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import ci_paper_gate as gate  # noqa: E402
from a4b.compiler import (  # noqa: E402
    compile_edge_views,
    export_open_core_views,
    materialize_open_core_views,
)
from a4b.diseases import LIST_REL, VIEWS_REL, load_disease_curies, load_disease_folders  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    SYNTH_DISEASE,
    SYNTH_DISEASE_ALT,
    SYNTH_DISEASE_RAW,
    stage_synth_kan129_papers,
)
import web.build as web_build  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
FOLDER_A = SYNTH_DISEASE_RAW
FOLDER_B = SYNTH_DISEASE_ALT.replace(":", "_")


pytestmark = pytest.mark.usefixtures("no_network")

def _resign(folder: Path) -> None:
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    for name in ("edges_open_core.json", "levels_open_core.json", "view_meta.json"):
        manifest["sha256"][name] = hashlib.sha256((folder / name).read_bytes()).hexdigest()
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")


@pytest.fixture(scope="module")
def stored(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A repo-shaped folder holding two synthetic stored views and the list naming them."""
    root = tmp_path_factory.mktemp("kan231_repo")
    work = root / "_work"
    build_open_targets_tables(OT_FIXTURE, work / "tables")
    compile_edge_views(work / "tables", work / "views", combine=["open_core"])
    views = root / VIEWS_REL
    export_open_core_views(work / "views", views / FOLDER_A, disease_id=SYNTH_DISEASE, release="26.09")
    shutil.copytree(views / FOLDER_A, views / FOLDER_B)
    edges = json.loads((views / FOLDER_B / "edges_open_core.json").read_text(encoding="utf-8"))
    for row in edges:
        if row["object_id"] == SYNTH_DISEASE:
            row["object_id"] = SYNTH_DISEASE_ALT
            row["object_name"] = "synthetic fixture condition B"
            row["assertion_id"] += "-b"
    (views / FOLDER_B / "edges_open_core.json").write_text(json.dumps(edges, indent=1) + "\n", encoding="utf-8")
    manifest = json.loads((views / FOLDER_B / "manifest.json").read_text(encoding="utf-8"))
    manifest["disease_id"] = SYNTH_DISEASE_ALT
    (views / FOLDER_B / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    _resign(views / FOLDER_B)
    shutil.rmtree(work)
    (root / LIST_REL).write_text(f"{FOLDER_A}\n{FOLDER_B}\n", encoding="utf-8")
    return root


@pytest.fixture(scope="module")
def reg(synth_reg: Registry) -> Registry:
    return synth_reg

def _rows(db: Path, table: str) -> list[tuple[Any, ...]]:
    with sqlite3.connect(db) as conn:
        return conn.execute(f"SELECT * FROM {table}").fetchall()


def test_materialise_two_diseases_into_one_views_file(stored: Path, tmp_path: Path) -> None:
    folders = [stored / VIEWS_REL / f for f in load_disease_folders(stored)]
    single = materialize_open_core_views(folders[0], tmp_path / "one")
    assert single["disease_id"] == SYNTH_DISEASE
    both = materialize_open_core_views(folders, tmp_path / "two")
    assert both["disease_ids"] == [SYNTH_DISEASE, SYNTH_DISEASE_ALT]
    db = tmp_path / "two" / "edges_open_core.sqlite"
    one_edges = _rows(tmp_path / "one" / "edges_open_core.sqlite", "edges")
    edges = _rows(db, "edges")
    with sqlite3.connect(db) as conn:
        by_object = dict(conn.execute("SELECT object_id, COUNT(*) FROM edges WHERE object_type = 'disease' GROUP BY 1"))
    assert by_object[SYNTH_DISEASE] == by_object[SYNTH_DISEASE_ALT]
    assert len(edges) > len(one_edges)
    assert len(_rows(db, "levels")) == len(_rows(tmp_path / "one" / "edges_open_core.sqlite", "levels"))
    meta = dict(_rows(db, "view_meta"))
    assert meta["n_edges"] == str(len(edges))


def test_materialise_refuses_unsafe_inputs(stored: Path, tmp_path: Path) -> None:
    a, b = (stored / VIEWS_REL / f for f in (FOLDER_A, FOLDER_B))
    with pytest.raises(ValueError, match="same disease more than once"):
        materialize_open_core_views([a, a], tmp_path / "dup")
    materialize_open_core_views([a, b], tmp_path / "out")
    with pytest.raises(FileExistsError):
        materialize_open_core_views([a, b], tmp_path / "out")
    other = tmp_path / "other_release"
    shutil.copytree(b, other)
    manifest = json.loads((other / "manifest.json").read_text(encoding="utf-8"))
    manifest["release"] = "26.12"
    (other / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="different releases"):
        materialize_open_core_views([a, other], tmp_path / "rel")
    clash = tmp_path / "clash"
    shutil.copytree(a, clash)
    manifest = json.loads((clash / "manifest.json").read_text(encoding="utf-8"))
    manifest["disease_id"] = SYNTH_DISEASE_ALT
    (clash / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    levels = json.loads((clash / "levels_open_core.json").read_text(encoding="utf-8"))
    levels[0]["value"] = 12345.0
    (clash / "levels_open_core.json").write_text(json.dumps(levels, indent=1) + "\n", encoding="utf-8")
    _resign(clash)
    with pytest.raises(ValueError, match="different content"):
        materialize_open_core_views([a, clash], tmp_path / "clash_out")


def test_export_and_site_show_both_diseases(stored: Path, reg: Registry, tmp_path: Path) -> None:
    folders = [stored / VIEWS_REL / f for f in load_disease_folders(stored)]
    materialize_open_core_views(folders, tmp_path / "views")
    papers = stage_synth_kan129_papers(tmp_path)
    summary = export_site_data(
        load_disease_curies(stored), papers, tmp_path / "views", tmp_path / "export", reg=reg,
        release_dir=tmp_path / "release",
    )
    assert [d["id"] for d in summary["diseases"]] == [SYNTH_DISEASE, SYNTH_DISEASE_ALT]
    for folder in (FOLDER_A, FOLDER_B):
        assert (tmp_path / "export" / f"{folder}.json").is_file()
    built = web_build.main([
        "--export-dir", str(tmp_path / "export"),
        "--map-release-meta", str(tmp_path / "release" / "map_release_meta.json"),
        "--out-dir", str(tmp_path / "dist"),
    ])
    assert built == 0
    pages = "\n".join(p.read_text(encoding="utf-8") for p in (tmp_path / "dist").rglob("*.html"))
    assert "synthetic fixture condition A" in pages and "synthetic fixture condition B" in pages


def test_gate_dry_run_passes_with_two_listed_diseases(stored: Path, reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(stored / "imports", repo / "imports")
    (repo / "scripts").mkdir()
    shutil.copyfile(REPO_ROOT / "scripts" / "check_path_leaks.py", repo / "scripts" / "check_path_leaks.py")
    shutil.copyfile(REPO_ROOT / "LICENSE-DATA.md", repo / "LICENSE-DATA.md")
    shutil.copytree(REPO_ROOT / "schema", repo / "schema")
    (repo / "papers").mkdir()
    entry = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.3" / "papers" / "PMC0000" / "PMC0000003"
    raw_blobs = {n: (entry / n).read_bytes() for n in ("paper.yaml", "experiments.yaml", "claims.yaml")}
    cls = gate.FileClassification(
        kind="new",
        pmcid="PMC0000003",
        shard="PMC0000",
        folder="papers/PMC0000/PMC0000003",
        files_by_name={n: {"filename": f"papers/PMC0000/PMC0000003/{n}"} for n in ("paper.yaml", "experiments.yaml", "claims.yaml")},
    )

    real_run = subprocess.run

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd and cmd[0] == "git":
            return real_run(cmd, **kwargs)
        if "check-paper" in cmd:
            out = {
                "result": "passed",
                "text_source": "fetched",
                "identity": "checked against the article's own identifiers",
                "licence": "checked against Europe PMC",
                "errors": [],
            }
        elif "check_path_leaks.py" in " ".join(cmd):
            out = {"scanned_count": 3, "skipped_count": 0, "hits": []}
        else:
            raise AssertionError(f"unexpected subprocess command: {cmd}")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out), stderr="")

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls_, *a, **kw: reg))
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1764936000")
    monkeypatch.setenv("GITHUB_SHA", "66fb017")
    out, errs = gate._stage_and_check_entry(repo, cls, raw_blobs)
    assert errs == []
    assert out is not None
