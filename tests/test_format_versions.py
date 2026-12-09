"""KAN-174: every released format version stays readable (docs/FORMAT_VERSIONS.md).

tests/fixtures/format_versions/<version>/ holds one frozen entry of each version in VERSIONS. The version 0.1 entry is
a copy of the stored paper PMC10724693, with a text made of its own quotes. The version 0.2 entry is the KAN-152
fixture made open access as the KAN-155 join test makes it, with invented claims, a model and a dataset added so that
its frozen normal rows pass through every rule of the normaliser. Every test is `guarded`: any failure, an error
included, ends with the rule. No test reaches the network.
"""

from __future__ import annotations

import functools
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sys
from typing import Any, Callable

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import paper_check_v02, paper_text, site  # noqa: E402
from a4b._sqlite import sqlite3  # noqa: E402
from a4b.check_paper import STORED_V01_FLAG  # noqa: E402
from a4b.checker import check_paper_dir  # noqa: E402
from a4b.cli import main  # noqa: E402
from a4b.compiler import compile_map, dataset_ids_seen, method_performance_rows, normal_claim_rows  # noqa: E402
from a4b.disease_view import load_entries  # noqa: E402
from a4b.normaliser import NORMALISED, NOT_NORMALISED, VERSIONS, entry_version, read_entry  # noqa: E402
from a4b.registry import Registry  # noqa: E402

FIX = REPO_ROOT / "tests" / "fixtures" / "format_versions"
V01 = FIX / "0.1"
V01_ENTRY = V01 / "papers" / "PMC1072" / "PMC10724693"
V02_ENTRY = FIX / "0.2" / "papers" / "PMC0000" / "PMC0000001"
V03_ENTRY = FIX / "0.3" / "papers" / "PMC0000" / "PMC0000003"
V04_ENTRY = FIX / "0.4" / "papers" / "PMC0000" / "PMC0000004"
LATER = [v for v in VERSIONS if v != "0.1"]
NEWEST = VERSIONS[-1]
RULE = ("A change to how a released format version is read needs a version bump, or an upgrade step applied when an "
        "entry is read; see docs/FORMAT_VERSIONS.md.")
# The entries under papers/ stored in a version older than the current one; every other entry is in the current one.
STORED_IN_AN_OLDER_VERSION: dict[str, str] = {}


def guarded(test: Callable[..., None]) -> Callable[..., None]:
    """The test, with any failure or error re-raised as a failure that ends with RULE."""
    @functools.wraps(test)
    def run(*args: Any, **kwargs: Any) -> None:
        try:
            test(*args, **kwargs)
        except (Exception, pytest.fail.Exception) as exc:
            raise AssertionError(f"{type(exc).__name__}: {exc}\n{RULE}") from exc
    return run


ENTRY_SUBFOLDERS = frozenset({"reviews", "reproductions"})


def walk_papers(
    papers_root: Path | None = None,
    *,
    repo_root: Path = REPO_ROOT,
) -> tuple[list[Path], list[str]]:
    """The entry folders under papers/, and each folder under it that cannot be read, or that holds no paper.yaml
    and holds a file or nothing at all (except reviews/ and reproductions/ directly inside an entry folder)."""
    root = repo_root / "papers" if papers_root is None else papers_root
    if not root.is_dir():
        return [], ["papers/ is not a folder"]
    entries: list[Path] = []
    entry_set: set[Path] = set()
    problems: list[str] = []

    def unreadable(err: OSError) -> None:
        problems.append(f"{Path(err.filename).relative_to(repo_root).as_posix()} cannot be read: {err.strerror}")

    for folder, dirs, files in os.walk(root, onerror=unreadable):
        dirs.sort()
        here = Path(folder)
        if "paper.yaml" in files:
            entries.append(here)
            entry_set.add(here)
        elif here.name in ENTRY_SUBFOLDERS and here.parent in entry_set:
            if dirs:
                problems.append(f"{here.relative_to(repo_root).as_posix()} holds unexpected subfolders: {', '.join(dirs)}")
                dirs[:] = []
        elif here != root and (files or not dirs):
            problems.append(f"{here.relative_to(repo_root).as_posix()} holds no paper.yaml")
    return entries, problems


STORED, NOT_ENTRIES = walk_papers()


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("a test reached for the network")

    monkeypatch.setattr(paper_text, "_http_get", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return Registry.load(REPO_ROOT)


def frozen_entry(version: str) -> Path:
    [paper_yaml] = (FIX / version / "papers").rglob("paper.yaml")
    return paper_yaml.parent


def frozen_rows(version: str) -> list[dict[str, Any]]:
    return json.loads((FIX / version / "expected_normal_rows.json").read_text(encoding="utf-8"))


def v01_claims() -> list[str]:
    return [c["claim_id"] for c in yaml.safe_load((V01_ENTRY / "claims.yaml").read_text(encoding="utf-8"))["claims"]]


def check_paper(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str]:
    code = main(["check-paper", *args])
    return code, capsys.readouterr().out


# Every released version has a fixture


@guarded
def test_every_released_version_has_a_frozen_entry() -> None:
    assert sorted(p.name for p in FIX.iterdir() if p.is_dir()) == sorted(VERSIONS), (
        "tests/fixtures/format_versions/ must hold one folder for each version in a4b.normaliser.VERSIONS"
    )
    for version in VERSIONS:
        entries = sorted((FIX / version / "papers").rglob("paper.yaml"))
        assert entries, f"no frozen entry for version {version}"
        assert {entry_version(p.parent) for p in entries} == {version}


# Version 0.1: read where it is read today, and left out of the claims map


@guarded
def test_v01_check_paper_gives_the_result_it_gives_today(capsys: pytest.CaptureFixture[str]) -> None:
    code, out = check_paper(capsys, str(V01_ENTRY), STORED_V01_FLAG, "--trusted-text-dir", str(V01 / "trusted_corpus"))
    expected = json.loads((V01 / "expected_check.json").read_text(encoding="utf-8"))
    assert expected["passed"] is True
    assert (code, json.loads(out)) == (0, expected)


@guarded
def test_v01_is_read_by_the_disease_view_and_the_compile(reg: Registry, tmp_path: Path) -> None:
    [entry] = load_entries(V01 / "papers", reg)
    assert (entry["paper_id"], [c["claim_id"] for c in entry["claims"]]) == ("PMC10724693", v01_claims())
    assert len(entry["links"]) == 3

    root = tmp_path / "repo"
    root.mkdir()
    for name in ("registry", "schema"):
        (root / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    shutil.copytree(V01 / "papers", root / "papers")
    (tmp_path / "vectors").mkdir()
    summary = compile_map(tmp_path / "vectors", tmp_path / "a4b.sqlite", repo_root=root)
    assert (summary["n_papers"], summary["n_claims"], summary["normalisation"]["n_claims_read"]) == (1, 14, 0)
    conn = sqlite3.connect(tmp_path / "a4b.sqlite")
    try:
        claims = [r[0] for r in conn.execute("SELECT claim_id FROM claims ORDER BY rowid")]
        normal = conn.execute("SELECT COUNT(*) FROM claims_normalised").fetchone()[0]
    finally:
        conn.close()
    assert (claims, normal) == (v01_claims(), 0)


@guarded
def test_v01_claims_are_left_out_of_the_claims_map_and_counted(reg: Registry) -> None:
    rows, years, left_out = site.claims_map_input(V01 / "papers", reg)
    assert (rows, years) == ([], {})
    assert left_out == [{"paper_id": "PMC10724693", "claim_id": cid, "reason": site.V01_LEFT_OUT}
                        for cid in v01_claims()]
    cmap = site.claims_map(rows, years, left_out, reg)
    assert (cmap["counts"]["left_out"], cmap["counts"]["claims"], cmap["links"]) == (14, 0, [])


# Version 0.2 and every later version: checked, read into frozen normal rows, and on the claims map


@pytest.mark.parametrize("version", LATER)
@guarded
def test_check_paper_passes_with_the_fixture_text(capsys: pytest.CaptureFixture[str], version: str) -> None:
    if version == NEWEST:
        code, out = check_paper(capsys, str(frozen_entry(version)), "--text", str(FIX / version / "paper.txt"), "--json")
        result = json.loads(out)
        assert (code, result["result"], result["errors"], result["marks"]) == (0, "passed", [], [])
    else:
        code, out = check_paper(capsys, str(frozen_entry(version)), "--text", str(FIX / version / "paper.txt"), "--json")
        refused = json.loads(out)
        assert code == 1 and refused["result"] == "refused"
        result = paper_check_v02.check_entry(
            frozen_entry(version), text_file=FIX / version / "paper.txt", fetch=False, allow_older_v02=True
        )
        assert (result["result"], result["errors"], result["marks"]) == ("passed", [], [])


@guarded
def test_v03_method_rows_are_the_frozen_ones(reg: Registry) -> None:
    entry = read_entry(V03_ENTRY, reg, REPO_ROOT)
    expected = json.loads((FIX / "0.3" / "expected_method_rows.json").read_text(encoding="utf-8"))
    assert method_performance_rows(entry) == expected


@pytest.mark.parametrize("version", LATER)
@guarded
def test_normal_rows_are_the_frozen_ones(reg: Registry, version: str) -> None:
    entry = read_entry(frozen_entry(version), reg, REPO_ROOT)
    rows, expected = normal_claim_rows(entry, dataset_ids_seen([entry])[entry["paper_id"]]), frozen_rows(version)
    changed = sorted({r["claim_id"] for r in rows if r not in expected} | {r["claim_id"] for r in expected if r not in rows})
    assert rows == expected, f"The normal rows of the frozen version {version} entry changed (claims {changed})."


@pytest.mark.parametrize("version", LATER)
@guarded
def test_the_frozen_rows_pass_through_every_normaliser_rule(version: str) -> None:
    kinds = {kind for r in frozen_rows(version) for kind in r["normalised"].split(",") if kind}
    assert kinds == set(NORMALISED) | set(NOT_NORMALISED)


@pytest.mark.parametrize("version", LATER)
@guarded
def test_claims_are_on_the_claims_map(reg: Registry, version: str) -> None:
    rows, years, left_out = site.claims_map_input(FIX / version / "papers", reg)
    cmap = site.claims_map(rows, years, left_out, reg)
    on_map = sorted(c["claim_id"] for lk in cmap["links"] for p in lk["papers"] for c in p["claims"])
    expected = frozen_rows(version)
    assert on_map == sorted(r["claim_id"] for r in expected)
    assert (cmap["counts"]["claims"], left_out, set(years)) == (len(expected), [], {r["paper_id"] for r in expected})


# Unknown versions

NEXT = f"0.{int(VERSIONS[-1].split('.')[1]) + 1}"
UNKNOWN = {"next_version": f'schema_version: "{NEXT}"\n', "number_newest": f"schema_version: {NEWEST}\n", "missing": ""}


def with_version(tmp_path: Path, line: str) -> tuple[Path, Path]:
    root = tmp_path / "papers"
    entry = root / "PMC0000" / "PMC0000004"
    shutil.copytree(V04_ENTRY, entry)
    paper = entry / "paper.yaml"
    text = paper.read_text(encoding="utf-8")
    assert text.count(f'schema_version: "{NEWEST}"\n') == 1
    paper.write_text(text.replace(f'schema_version: "{NEWEST}"\n', line), encoding="utf-8")
    return root, entry


@pytest.mark.parametrize("line", UNKNOWN.values(), ids=UNKNOWN.keys())
@guarded
def test_an_unknown_version_fails_loudly_where_the_map_reads(reg: Registry, tmp_path: Path, line: str) -> None:
    root, entry = with_version(tmp_path, line)
    not_known = re.escape(f"is not one of {', '.join(VERSIONS)}")
    with pytest.raises(ValueError, match=not_known):
        entry_version(entry)
    with pytest.raises(ValueError, match=not_known):
        site.claims_map_input(root, reg)


@guarded
def test_check_paper_refuses_the_number_0_3_in_the_current_check(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, entry = with_version(tmp_path, UNKNOWN["number_newest"])
    code, out = check_paper(capsys, str(entry))
    assert code == 1
    assert out.splitlines() == [f'FORMAT  schema_version is the number {NEWEST}; write it in quotes: schema_version: "{NEWEST}"',
                                "RESULT: refused (1 problem(s))"]


@guarded
def test_check_paper_refuses_the_next_version(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, entry = with_version(tmp_path, UNKNOWN["next_version"])
    code, out = check_paper(capsys, str(entry))
    assert code == 1
    refusal = f"paper.yaml: schema_version is '{NEXT}'; a new entry states schema_version: \"{NEWEST}\""
    assert out.splitlines() == [f"FORMAT  {refusal}", "RESULT: refused (1 problem(s))"]


@guarded
def test_check_paper_sends_an_entry_with_no_version_to_the_v01_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, entry = with_version(tmp_path, UNKNOWN["missing"])
    code, out = check_paper(capsys, str(entry), STORED_V01_FLAG)
    result = json.loads(out)
    assert (code, result["passed"]) == (1, False)
    assert "SCHEMA[paper.yaml]: $: missing required property 'schema_version'" in result["hard_errors"]


# Every stored entry still reads


@guarded
def test_every_folder_under_papers_is_a_stored_entry() -> None:
    assert STORED, "no paper.yaml under papers/"
    assert NOT_ENTRIES == [], "every folder under papers/ is a readable entry folder with its paper.yaml, or a shard"


@pytest.mark.parametrize("subfolder", ["reviews", "reproductions"])
@guarded
def test_walk_papers_accepts_reviews_and_reproductions_only_inside_entries(tmp_path: Path, subfolder: str) -> None:
    papers_root = tmp_path / "papers"
    entry_dir = papers_root / "PMC1176" / "PMC11768510"
    sub_dir = entry_dir / subfolder
    sub_dir.mkdir(parents=True)
    (entry_dir / "paper.yaml").write_text("schema_version: '0.2'\n", encoding="utf-8")
    (sub_dir / "alice.yaml").write_text("note: ok\n", encoding="utf-8")

    entries, problems = walk_papers(papers_root, repo_root=tmp_path)
    assert entries == [entry_dir]
    assert problems == []

    orphan_dir = papers_root / "PMC1176" / subfolder
    orphan_dir.mkdir(parents=True)
    (orphan_dir / "orphan.yaml").write_text("note: bad\n", encoding="utf-8")

    _, orphan_problems = walk_papers(papers_root, repo_root=tmp_path)
    assert orphan_problems == [f"papers/PMC1176/{subfolder} holds no paper.yaml"]

    nested_dir = sub_dir / "nested"
    nested_dir.mkdir()
    (nested_dir / "paper.yaml").write_text("schema_version: '0.2'\n", encoding="utf-8")
    entries_with_nested, nested_problems = walk_papers(papers_root, repo_root=tmp_path)
    assert entries_with_nested == [entry_dir]
    assert f"papers/PMC1176/PMC11768510/{subfolder} holds unexpected subfolders: nested" in nested_problems


@pytest.mark.parametrize("entry", STORED, ids=[p.relative_to(REPO_ROOT).as_posix() for p in STORED])
@guarded
def test_every_stored_entry_still_reads(reg: Registry, entry: Path) -> None:
    where = entry.relative_to(REPO_ROOT).as_posix()
    version = entry_version(entry)
    assert version == VERSIONS[-1] or STORED_IN_AN_OLDER_VERSION.get(where) == version, (
        f"{where} is version {version}; a new entry is written in the current version, {VERSIONS[-1]}"
    )
    if version == "0.1":
        load_entries(entry, reg)
    else:
        read_entry(entry, reg, REPO_ROOT)


@guarded
def test_the_v01_paper_under_papers_passes_the_v01_check() -> None:
    """The version 0.1 check also reads the datasets/ that the paper's links name, so it is kept apart from the test
    above, which needs only papers/. The text is the frozen 0.1 entry's."""
    for where, version in STORED_IN_AN_OLDER_VERSION.items():
        if version == "0.1":
            result = check_paper_dir(REPO_ROOT / where, repo_root=REPO_ROOT, trusted_text_dir=V01 / "trusted_corpus")
            assert (result.passed, result.hard_errors) == (True, []), f"{where} fails the version 0.1 check"
