"""KAN-231: the disease views come from one list file, not from code or workflow text."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import ci_paper_gate as gate  # noqa: E402
from a4b import cli  # noqa: E402
from a4b.diseases import LIST_REL, VIEWS_REL, load_disease_curies, load_disease_folders  # noqa: E402
from a4b.registry import Registry  # noqa: E402

WORKFLOWS = REPO_ROOT / ".github" / "workflows"
LITERAL = re.compile(r"MONDO[_:]0001734")


def _repo(tmp_path: Path, listed: str | None, folders: tuple[str, ...]) -> Path:
    repo = tmp_path / "repo"
    views = repo / VIEWS_REL
    views.mkdir(parents=True)
    for f in folders:
        (views / f).mkdir()
    if listed is not None:
        (repo / LIST_REL).write_text(listed, encoding="utf-8")
    return repo


def test_two_disease_fixture_is_listed_in_order_with_comments_and_curies(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "# header\nTEST_0000001\n\nTEST_0000002  # second\n", ("TEST_0000001", "TEST_0000002"))
    assert load_disease_folders(repo) == ["TEST_0000001", "TEST_0000002"]
    assert load_disease_curies(repo) == ["TEST_0000001".replace("_", ":"), "TEST_0000002".replace("_", ":")]


def test_real_list_matches_stored_folders() -> None:
    assert load_disease_folders(REPO_ROOT) == sorted(
        p.name for p in (REPO_ROOT / VIEWS_REL).iterdir() if p.is_dir()
    )


@pytest.mark.parametrize(
    "listed, folders, message",
    [
        (None, ("TEST_0000001",), "is missing"),
        ("", ("TEST_0000001",), "lists no diseases"),
        ("# only a comment\n", ("TEST_0000001",), "lists no diseases"),
        ("test_0000001\n", ("TEST_0000001",), "invalid disease ID"),
        ("TEST:0000001\n", ("TEST_0000001",), "invalid disease ID"),
        ("TEST_0000001 TEST_0000002\n", ("TEST_0000001",), "invalid disease ID"),
        ("../TEST_0000001\n", ("TEST_0000001",), "invalid disease ID"),
        ("TEST_0000001\nTEST_0000001\n", ("TEST_0000001",), "duplicate"),
        ("TEST_0000001\nTEST_0000002\n", ("TEST_0000001",), "has no folder"),
        ("TEST_0000001\n", ("TEST_0000001", "TEST_0000002"), "not listed"),
    ],
)
def test_list_refusals(tmp_path: Path, listed: str | None, folders: tuple[str, ...], message: str) -> None:
    repo = _repo(tmp_path, listed, folders)
    with pytest.raises(ValueError, match=message) as exc:
        load_disease_folders(repo)
    assert str(tmp_path) not in str(exc.value)


def test_cli_diseases_prints_list_and_refuses_on_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _repo(tmp_path, "TEST_0000001\nTEST_0000002\n", ("TEST_0000001", "TEST_0000002"))
    assert cli.main(["diseases", "--root", str(repo), "--curie"]) == 0
    assert capsys.readouterr().out.split() == ["TEST:0000001", "TEST:0000002"]
    assert cli.main(["diseases", "--root", str(repo)]) == 0
    assert capsys.readouterr().out.split() == ["TEST_0000001", "TEST_0000002"]
    (repo / LIST_REL).unlink()
    assert cli.main(["diseases", "--root", str(repo)]) == 1
    assert "is missing" in capsys.readouterr().err


def test_site_commands_default_to_the_list(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = _repo(tmp_path, "TEST_0000001\n", ("TEST_0000001",))
    monkeypatch.chdir(repo)
    assert cli._listed_curies() == ["TEST:0000001"]


def _gate_dry_run(repo: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    (repo / "scripts").mkdir(exist_ok=True)
    shutil.copyfile(REPO_ROOT / "scripts" / "check_path_leaks.py", repo / "scripts" / "check_path_leaks.py")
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

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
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

    reg = Registry.load(REPO_ROOT)
    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls_, *a, **kw: reg))
    out, errs = gate._stage_and_check_entry(repo, cls, raw_blobs)
    assert out is None
    return errs


@pytest.mark.parametrize(
    "listed, folders, message",
    [
        (None, (), "diseases.txt is missing"),
        ("TEST_0000001\n", ("TEST_0000001", "TEST_0000002"), "not listed in diseases.txt"),
        ("TEST_0000001\nTEST_0000002\n", ("TEST_0000001",), "TEST_0000002 has no folder"),
    ],
)
def test_gate_dry_run_refuses_on_bad_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listed: str | None, folders: tuple[str, ...], message: str
) -> None:
    repo = _repo(tmp_path, listed, folders)
    errs = _gate_dry_run(repo, monkeypatch)
    assert len(errs) == 1
    assert "site export dry-run failed" in errs[0] and message in errs[0]
    assert str(tmp_path) not in errs[0]


def test_workflows_do_not_hard_wire_the_disease() -> None:
    for name in ("pages.yml", "health_check.yml", "refresh_ot_slice.yml"):
        assert not LITERAL.search((WORKFLOWS / name).read_text(encoding="utf-8")), name
    refresh = (WORKFLOWS / "refresh_ot_slice.yml").read_text(encoding="utf-8")
    assert "a4b sync-diseases" in refresh
    assert "--verify-bundle" in refresh
    assert "--sync-bundle" in refresh


def test_site_code_has_no_hard_wired_disease() -> None:
    targets = [
        REPO_ROOT / rel
        for rel in ("scripts/ci_paper_gate.py", "web/build.py", "src/a4b/cli.py", "src/a4b/diseases.py")
    ]
    gate_modules = sorted((REPO_ROOT / "scripts" / "_paper_gate").rglob("*.py"))
    assert gate_modules
    targets.extend(gate_modules)
    cli_modules = sorted((REPO_ROOT / "src" / "a4b" / "_cli").rglob("*.py"))
    assert cli_modules
    targets.extend(cli_modules)
    for path in targets:
        assert not LITERAL.search(path.read_text(encoding="utf-8")), path.relative_to(REPO_ROOT)
