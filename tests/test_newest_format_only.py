"""`a4b check-paper` accepts a new entry only in the newest format. An entry in format 0.1, or with no schema_version,
is refused with exit 1, and the format 0.1 check runs only with the option kept for the entries already stored."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import check_paper, paper_check_v02  # noqa: E402
from a4b.check_paper import STORED_V01_FLAG  # noqa: E402
from a4b.checker import check_paper_dir  # noqa: E402
from a4b.cli import main  # noqa: E402
from a4b.normaliser import VERSIONS  # noqa: E402

DEMO_ID, FAKE_ID = "PMC0000001", "PMC0000999"
EXAMPLES = REPO_ROOT / "examples"
V02_ENTRY = REPO_ROOT / "tests" / "fixtures" / "kan152" / "valid_entry"
V03_ENTRY = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.3" / "papers" / "PMC0000" / "PMC0000003"
REFUSAL = 'format 0.1 is no longer accepted for new entries; write schema_version: "0.4"'
STATED = f"FORMAT  paper.yaml: states format 0.1; {REFUSAL}"
NOT_STATED = f"FORMAT  paper.yaml: states no schema_version, which is format 0.1; {REFUSAL}"
ONE_PROBLEM = "RESULT: refused (1 problem(s))"


def invented_v01_entry(tmp_path: Path, schema_version: Any = "0.1") -> Path:
    """An invented format 0.1 entry in a tree laid out like examples/, with links to the registry and the schemas:
    closed access, each quote replaced by a made-up sentence_sha256, and no reference text anywhere. With
    schema_version None, paper.yaml states none."""
    root = tmp_path / "repo"
    folder = root / "papers" / FAKE_ID[:7] / FAKE_ID
    folder.mkdir(parents=True)
    for linked in EXAMPLES.iterdir():
        if linked.is_symlink():
            (root / linked.name).symlink_to(linked.resolve(strict=True), target_is_directory=True)
    shutil.copytree(EXAMPLES / "datasets", root / "datasets")
    for name in ("paper", "experiments", "claims"):
        text = (REPO_ROOT / "tests" / "fixtures" / "kan144" / "v0_1_demo" / f"{name}.yaml").read_text(encoding="utf-8")
        (folder / f"{name}.yaml").write_text(text.replace(DEMO_ID, FAKE_ID), encoding="utf-8")
    paper = yaml.safe_load((folder / "paper.yaml").read_text(encoding="utf-8"))
    paper.update(access_status="closed_access", title="FAKE_TITLE of an invented paper", schema_version=schema_version)
    paper.pop("license", None)
    if schema_version is None:
        del paper["schema_version"]
    (folder / "paper.yaml").write_text(yaml.safe_dump(paper, sort_keys=False), encoding="utf-8")
    claims = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))
    for claim in claims["claims"]:
        del claim["locator"]["quote"]
        claim["locator"].update(sentence_sha256="a" * 64, short_anchor="FAKE_ANCHOR words never written")
    (folder / "claims.yaml").write_text(yaml.safe_dump(claims, sort_keys=False), encoding="utf-8")
    return folder


def run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, list[str]]:
    code = main(["check-paper", *args])
    return code, capsys.readouterr().out.splitlines()


@pytest.fixture
def old_check_must_not_run(monkeypatch: pytest.MonkeyPatch) -> None:
    def must_not_run(*args: object, **kwargs: object) -> None:
        raise AssertionError("the format 0.1 check ran")

    monkeypatch.setattr(check_paper, "check_paper_dir", must_not_run)


def test_the_newest_version_is_the_one_the_refusal_names() -> None:
    assert check_paper.NEWEST == VERSIONS[-1] == "0.4"


def test_the_invented_closed_access_entry_still_passes_the_format_0_1_check_itself(tmp_path: Path) -> None:
    """The attack: nothing in the format 0.1 check reads a text for a closed-access entry."""
    result = check_paper_dir(invented_v01_entry(tmp_path))
    assert result.passed, result.hard_errors


def test_the_invented_format_0_1_entry_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], old_check_must_not_run: None
) -> None:
    assert run(capsys, str(invented_v01_entry(tmp_path))) == (1, [STATED, ONE_PROBLEM])


def test_the_invented_entry_is_refused_as_ci_runs_it(tmp_path: Path) -> None:
    folder = invented_v01_entry(tmp_path)
    for command in (["-m", "a4b.cli", "check-paper"], ["-m", "a4b.check_paper"]):
        done = subprocess.run(
            [sys.executable, *command, str(folder)], env={"PYTHONPATH": str(REPO_ROOT / "src")}, capture_output=True,
            text=True,
        )
        assert (done.returncode, done.stdout.splitlines()) == (1, [STATED, ONE_PROBLEM]), done.stderr


def test_an_entry_with_no_schema_version_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], old_check_must_not_run: None
) -> None:
    assert run(capsys, str(invented_v01_entry(tmp_path, None))) == (1, [NOT_STATED, ONE_PROBLEM])


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("schema_version: 0.1", 'FORMAT  paper.yaml: schema_version is 0.1; a new entry states schema_version: "0.4"'),
        ("schema_version: 1", 'FORMAT  paper.yaml: schema_version is 1; a new entry states schema_version: "0.4"'),
        ("schema_version: true", 'FORMAT  paper.yaml: schema_version is True; a new entry states schema_version: "0.4"'),
        ("schema_version: false", 'FORMAT  paper.yaml: schema_version is False; a new entry states schema_version: "0.4"'),
        ("schema_version: 0", 'FORMAT  paper.yaml: schema_version is 0; a new entry states schema_version: "0.4"'),
        ('schema_version: ""', "FORMAT  paper.yaml: schema_version is ''; a new entry states schema_version: \"0.4\""),
        ("schema_version: []", 'FORMAT  paper.yaml: schema_version is []; a new entry states schema_version: "0.4"'),
        ('schema_version: ["0.1"]', "FORMAT  paper.yaml: schema_version is ['0.1']; a new entry states schema_version: \"0.4\""),
        ('schema_version: {v: "0.1"}', "FORMAT  paper.yaml: schema_version is {'v': '0.1'}; a new entry states schema_version: \"0.4\""),
        ('schema_version: "0.1 "', "FORMAT  paper.yaml: schema_version is '0.1 '; a new entry states schema_version: \"0.4\""),
        ('schema_version: "0.10"', "FORMAT  paper.yaml: schema_version is '0.10'; a new entry states schema_version: \"0.4\""),
        ('schema_version: "0.5"', "FORMAT  paper.yaml: schema_version is '0.5'; a new entry states schema_version: \"0.4\""),
    ],
)
@pytest.mark.parametrize("opt_in", [[], [STORED_V01_FLAG]], ids=["default", "opt_in"])
def test_an_odd_schema_version_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], old_check_must_not_run: None, line: str, message: str,
    opt_in: list[str],
) -> None:
    folder = invented_v01_entry(tmp_path)
    paper = folder / "paper.yaml"
    text = paper.read_text(encoding="utf-8")
    assert "schema_version: '0.1'\n" in text
    paper.write_text(text.replace("schema_version: '0.1'\n", line + "\n"), encoding="utf-8")
    assert run(capsys, str(folder), *opt_in) == (1, [message, ONE_PROBLEM])


@pytest.mark.parametrize("line", ["schema_version: null", "schema_version: ~", "schema_version:"])
def test_an_empty_schema_version_is_refused_as_none(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], old_check_must_not_run: None, line: str
) -> None:
    folder = invented_v01_entry(tmp_path)
    paper = folder / "paper.yaml"
    text = paper.read_text(encoding="utf-8")
    assert "schema_version: '0.1'\n" in text
    paper.write_text(text.replace("schema_version: '0.1'\n", line + "\n"), encoding="utf-8")
    assert run(capsys, str(folder)) == (1, [NOT_STATED, ONE_PROBLEM])


@pytest.mark.parametrize("options", [["--json"], ["--no-fetch"], ["--text", "t.txt"], ["--trusted-text-dir", "corpus"]])
@pytest.mark.parametrize("schema_version", ["0.1", None])
def test_no_option_but_the_opt_in_brings_the_old_check_back(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], old_check_must_not_run: None, options: list[str],
    schema_version: str | None,
) -> None:
    code = main(["check-paper", str(invented_v01_entry(tmp_path, schema_version)), *options])
    out = capsys.readouterr().out
    assert code == 1
    if "--json" in options:
        refused = json.loads(out)
        assert refused["result"] == "refused"
        assert [e["message"] for e in refused["errors"]] == [(STATED if schema_version else NOT_STATED)[len("FORMAT  "):]]
    else:
        assert out.splitlines() == [STATED if schema_version else NOT_STATED, ONE_PROBLEM]


def test_the_version_0_2_check_run_alone_refuses_the_invented_entry(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = paper_check_v02.main([str(invented_v01_entry(tmp_path)), "--no-fetch"])
    lines = capsys.readouterr().out.splitlines()
    assert code == 1
    assert lines[0] == "FORMAT  schema_version is '0.1', not '0.4'; an older format is no longer accepted for new entries"
    assert lines[-1].startswith("RESULT: refused")


@pytest.mark.parametrize("line", [None, "schema_version: null"])
def test_the_version_0_2_check_refuses_missing_schema_version_truthfully(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], line: str | None
) -> None:
    folder = invented_v01_entry(tmp_path, None)
    if line is not None:
        paper = folder / "paper.yaml"
        paper.write_text(paper.read_text(encoding="utf-8") + line + "\n", encoding="utf-8")
    code = paper_check_v02.main([str(folder), "--no-fetch"])
    lines = capsys.readouterr().out.splitlines()
    assert code == 1
    assert lines[0] == 'FORMAT  paper.yaml states no schema_version; a new entry states schema_version: "0.4"'
    assert "an older format" not in lines[0]


@pytest.mark.parametrize(
    ("line", "repr_val"),
    [
        ("schema_version: 0.1", "0.1"),
        ("schema_version: true", "True"),
        ('schema_version: "0.5"', "'0.5'"),
        ("schema_version: []", "[]"),
    ],
)
def test_the_version_0_2_check_refuses_other_versions_truthfully(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], line: str, repr_val: str
) -> None:
    folder = invented_v01_entry(tmp_path)
    paper = folder / "paper.yaml"
    paper.write_text(paper.read_text(encoding="utf-8").replace("schema_version: '0.1'\n", line + "\n"), encoding="utf-8")
    code = paper_check_v02.main([str(folder), "--no-fetch"])
    lines = capsys.readouterr().out.splitlines()
    assert code == 1
    assert lines[0] == f'FORMAT  schema_version is {repr_val}, not \'0.4\'; a new entry states schema_version: "0.4"'
    assert "an older format" not in lines[0]
    assert "write it in quotes" not in lines[0]


def test_unknown_version_refusal_uses_newest_constant(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, old_check_must_not_run: None
) -> None:
    folder = invented_v01_entry(tmp_path)
    paper = folder / "paper.yaml"
    paper.write_text(paper.read_text(encoding="utf-8").replace("schema_version: '0.1'\n", 'schema_version: "9.9"\n'), encoding="utf-8")
    monkeypatch.setattr(check_paper, "NEWEST", "0.4")
    assert run(capsys, str(folder)) == (
        1,
        ['FORMAT  paper.yaml: schema_version is \'9.9\'; a new entry states schema_version: "0.4"', ONE_PROBLEM],
    )


@pytest.mark.parametrize("abbrev", ["--s", "--st", "--stored", "--stored-format"])
def test_abbreviations_of_the_opt_in_are_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], old_check_must_not_run: None, abbrev: str
) -> None:
    folder = invented_v01_entry(tmp_path)
    with pytest.raises(SystemExit) as exc:
        main(["check-paper", str(folder), abbrev])
    assert exc.value.code == 3
    assert "unrecognized arguments" in capsys.readouterr().err


def test_abbreviations_of_v02_flags_are_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        paper_check_v02.main([str(invented_v01_entry(tmp_path)), "--no"])
    assert exc.value.code == 3
    assert "unrecognized arguments" in capsys.readouterr().err


@pytest.mark.parametrize("schema_version", ["0.1", None])
def test_the_opt_in_still_runs_the_format_0_1_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], schema_version: str | None
) -> None:
    folder = invented_v01_entry(tmp_path, schema_version)
    expected = check_paper_dir(folder)
    code = main(["check-paper", str(folder), STORED_V01_FLAG])
    assert json.loads(capsys.readouterr().out) == expected.__dict__
    assert code == (0 if expected.passed else 1)
    assert expected.passed is (schema_version == "0.1")


def test_the_opt_in_runs_the_format_0_1_check_on_the_stored_example(capsys: pytest.CaptureFixture[str]) -> None:
    v01_fixture = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.1"
    code = main([
        "check-paper",
        str(v01_fixture / "papers" / "PMC1072" / "PMC10724693"),
        STORED_V01_FLAG,
        "--trusted-text-dir",
        str(v01_fixture / "trusted_corpus"),
    ])
    assert code == 0 and json.loads(capsys.readouterr().out)["passed"] is True


@pytest.mark.parametrize("opt_in", [[], [STORED_V01_FLAG]], ids=["default", "opt_in"])
def test_a_format_0_2_entry_goes_to_the_version_0_2_check_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old_check_must_not_run: None, opt_in: list[str]
) -> None:
    seen: list[list[str]] = []

    def spy(argv: list[str]) -> int:
        seen.append(argv)
        return 0

    monkeypatch.setattr(paper_check_v02, "main", spy)
    folder = tmp_path / "entry"
    shutil.copytree(V02_ENTRY, folder)
    assert main(["check-paper", str(folder), "--no-fetch", *opt_in]) == 0
    assert seen == [["--no-fetch", "--", str(folder)]]


def test_the_help_says_what_the_opt_in_is_for(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["check-paper", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert f"the check of a new paper entry, which is in format {check_paper.NEWEST}" in text
    assert STORED_V01_FLAG in text
    assert "already stores in format 0.1; not for a new entry" in text
    assert f"unless it is in format {check_paper.NEWEST}" in text


def test_cli_help_describes_check_paper_as_format_0_2(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert f"Check a paper entry in format {check_paper.NEWEST}" in text


def opt_in_uses(text: str) -> list[str]:
    """Each word of a workflow that argparse would read as the opt-in: the option, or any prefix of it that is longer
    than the two dashes."""
    words = re.split(r"[\s\"'=;|&(),\[\]]+", text)
    return [w for w in words if len(w) > 2 and STORED_V01_FLAG.startswith(w)]


def test_the_search_for_the_opt_in_finds_it_and_its_abbreviations() -> None:
    assert opt_in_uses(f'for d in $PAPERS; do a4b check-paper "$d" {STORED_V01_FLAG}; done') == [STORED_V01_FLAG]
    assert opt_in_uses("run: a4b check-paper --stored $d") == ["--stored"]
    assert opt_in_uses("run: a4b check-paper $d --s") == ["--s"]
    assert opt_in_uses('for d in $DATASETS; do a4b check-dataset "$d" --static-only; done') == []


def _workflow_files() -> list[Path]:
    workflows_dir = REPO_ROOT / ".github" / "workflows"
    return sorted(p for p in workflows_dir.iterdir() if p.is_file() and p.suffix in (".yml", ".yaml"))


def _script_files() -> list[Path]:
    return sorted(
        p for p in (REPO_ROOT / "scripts").rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix not in (".pyc", ".pyo")
    )


def test_no_workflow_passes_the_opt_in() -> None:
    workflows = _workflow_files()
    assert [p.name for p in workflows] and "ci.yml" in [p.name for p in workflows]
    trusted_writer = REPO_ROOT / "src" / "a4b" / "trusted_verifications.py"
    for path in [*workflows, *_script_files(), trusted_writer]:
        text = path.read_text(encoding="utf-8")
        assert opt_in_uses(text) == [], f"{path} passes {STORED_V01_FLAG}; no check of a pull request may"
        assert "stored-format" not in text and "stored_format" not in text
        assert "check_paper_dir" not in text and "a4b.check_paper" not in text


def test_the_workflow_checks_papers_with_check_paper_and_nothing_else() -> None:
    text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    stage1_line = 'for d in $PAPERS; do a4b check-paper "$d"; done'
    stage2_line = 'for d in $papers; do a4b check-paper "trusted/$d"; done'
    stored_line = 'a4b check-paper "$d" --no-fetch'
    assert text.count(stage1_line) == 1
    assert text.count(stage2_line) == 1
    assert text.count(stored_line) == 1
    assert text.count("check-paper") == 3
    assert "a4b.check_paper" not in text and "check_paper_dir" not in text
    for line in text.splitlines():
        if "check-paper" in line:
            assert line.strip() in (stage1_line, stage2_line, stored_line)
    writer_text = (REPO_ROOT / "src" / "a4b" / "trusted_verifications.py").read_text(encoding="utf-8")
    assert writer_text.count("check_paper.main(") == 1
    assert "--verifications-dir" in writer_text and "--verify-licence" in writer_text
    assert STORED_V01_FLAG not in writer_text and "--no-fetch" not in writer_text
    for path in _workflow_files():
        other = path.read_text(encoding="utf-8")
        if path.name == "ci.yml":
            continue
        if path.name == "trusted_verifications.yml":
            assert "scripts/write_trusted_verifications.py" in other
            assert "check-paper" not in other and "check_paper" not in other
            continue
        assert "check-paper" not in other and "check_paper" not in other


def test_join_guide_forbids_stored_format_flag() -> None:
    assert "stored-format" not in (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")
