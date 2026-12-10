"""KAN-155 join path: `a4b check-paper` sends a format 0.2 entry to the version 0.2 check and keeps the format 0.1
check for any other folder; docs/JOIN.md names only commands the CLI has; the pull request template has the lines the
site reads."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import socket
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import check_paper, paper_check_v02, paper_text  # noqa: E402
from a4b.check_paper import STORED_V01_FLAG  # noqa: E402
from a4b.checker import CheckResult, check_paper_dir  # noqa: E402
from a4b.cli import main  # noqa: E402

V02_ENTRY = REPO_ROOT / "tests" / "fixtures" / "kan152" / "valid_entry"
PAPER_TEXT = REPO_ROOT / "tests" / "fixtures" / "kan155" / "paper.txt"
V01_ENTRY = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.1" / "papers" / "PMC1072" / "PMC10724693"
V01_CORPUS = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.1" / "trusted_corpus"
JOIN = REPO_ROOT / "docs" / "JOIN.md"
TEMPLATE = REPO_ROOT / ".github" / "pull_request_template.md"
# Subcommands JOIN.md names before they are on this branch. find-papers is on kan-168-find-papers and merges before
# the alpha. The test fails once a pending subcommand is in the CLI, so the allowance is taken out when it merges.
PENDING_SUBCOMMANDS: set[str] = set()
QUOTES = {
    "K152.c01": "FAKE_GENE_1 RNA was higher in fixture disease A donors than in fixture healthy donors.",
    "K152.c02": "FAKE_GENE_1 and FAKE_GENE_2 levels rose together across fixture donors.",
    "K152.c04": "Fixture sign A marked fixture disease A in every cohort.",
    "K152.c05": "Higher FAKE_GENE_3 predicted fixture outcome B.",
}


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> Any:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("a test reached for the network")

    monkeypatch.setattr(paper_text, "_http_get", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)


def open_access_entry(tmp_path: Path, quote_c01: str = QUOTES["K152.c01"]) -> Path:
    folder = tmp_path / "PMC0000001"
    shutil.copytree(V02_ENTRY, folder)
    docs = {n: yaml.safe_load((folder / f"{n}.yaml").read_text(encoding="utf-8")) for n in ("paper", "experiments", "claims")}
    for doc in docs.values():
        doc["schema_version"] = "0.4"
    docs["paper"].update(access_status="open_access_reuse", license="CC-BY-4.0", pmcid="PMC0000001")
    for claim in docs["claims"]["claims"]:
        if claim["claim_id"] in QUOTES:
            claim["locator"]["quote"] = quote_c01 if claim["claim_id"] == "K152.c01" else QUOTES[claim["claim_id"]]
    for name, doc in docs.items():
        (folder / f"{name}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return folder


def run(capsys: pytest.CaptureFixture[str], fn: Any, args: list[str]) -> tuple[int, str]:
    code = fn(args)
    return code, capsys.readouterr().out


# The dispatch

@pytest.mark.parametrize(
    ("options", "expected_code", "result_line"),
    [
        (["--text", str(PAPER_TEXT)], 0, "RESULT: passed"),
        (["--no-fetch"], 2, "RESULT: not checked: --no-fetch was given"),
        (["--text", str(PAPER_TEXT), "--json"], 0, None),
    ],
)
def test_v02_entry_gets_the_v02_check_output_and_exit_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], options: list[str], expected_code: int, result_line: str | None
) -> None:
    folder = str(open_access_entry(tmp_path))
    code, out = run(capsys, main, ["check-paper", folder, *options])
    direct_code, direct_out = run(capsys, paper_check_v02.main, [folder, *options])
    assert (code, out) == (direct_code, direct_out)
    assert code == expected_code
    if result_line is None:
        assert json.loads(out)["result"] == "passed"
    else:
        assert out.splitlines()[-1].startswith(result_line)


def test_v02_entry_refused_by_a_quote_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder = str(open_access_entry(tmp_path, quote_c01="FAKE_GENE_1 RNA was lower in every fixture donor."))
    code, out = run(capsys, main, ["check-paper", folder, "--text", str(PAPER_TEXT)])
    assert code == 1
    assert out.splitlines()[0].startswith("QUOTE   K152.c01: quote not found in the paper")
    assert out.splitlines()[-1] == "RESULT: refused (1 problem(s))"


def test_v02_entry_with_no_options_fetches_nothing_for_a_closed_access_paper(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder = tmp_path / "closed"
    shutil.copytree(V02_ENTRY, folder)
    for fname in ("paper.yaml", "experiments.yaml", "claims.yaml"):
        p = folder / fname
        p.write_text(p.read_text(encoding="utf-8").replace('schema_version: "0.2"', 'schema_version: "0.4"'), encoding="utf-8")
    code, out = run(capsys, main, ["check-paper", str(folder)])
    assert code == 1
    assert "QUOTE   K152.c04: rests_on is text but locator has neither quote nor sentence_sha256" in out.splitlines()
    assert out.splitlines()[-1] == "RESULT: refused (4 problem(s))"


def test_v02_bad_text_file_exits_3(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _ = run(capsys, main, ["check-paper", str(V02_ENTRY), "--text", str(tmp_path / "absent.txt")])
    assert code == 3


def test_unquoted_version_goes_to_the_v02_check(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder = tmp_path / "entry"
    shutil.copytree(V02_ENTRY, folder)
    paper = folder / "paper.yaml"
    paper.write_text(paper.read_text(encoding="utf-8").replace('schema_version: "0.2"', "schema_version: 0.4"), encoding="utf-8")
    code, out = run(capsys, main, ["check-paper", str(folder)])
    assert code == 1
    assert "write it in quotes" in out


@pytest.mark.parametrize(
    ("options", "forwarded"),
    [
        ([], []),
        (["--no-fetch"], ["--no-fetch"]),
        (["--json", "--text", "t.txt", "--no-fetch"], ["--text=t.txt", "--no-fetch", "--json"]),
    ],
)
def test_v02_options_are_passed_through(
    monkeypatch: pytest.MonkeyPatch, options: list[str], forwarded: list[str]
) -> None:
    seen: list[list[str]] = []

    def spy(argv: list[str]) -> int:
        seen.append(argv)
        return 7

    monkeypatch.setattr(paper_check_v02, "main", spy)
    assert main(["check-paper", str(V02_ENTRY), *options]) == 7
    assert seen == [[*forwarded, "--", str(V02_ENTRY)]]


def test_dash_prefixed_folder_and_text_file_reach_the_v02_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    open_access_entry(tmp_path).rename(tmp_path / "-entry")
    shutil.copy(PAPER_TEXT, tmp_path / "-paper.txt")
    monkeypatch.chdir(tmp_path)
    code, out = run(capsys, main, ["check-paper", "--text=-paper.txt", "--", "-entry"])
    assert code == 0
    assert out.splitlines()[-1].startswith("RESULT: passed")


def test_v01_entry_behaves_as_before(capsys: pytest.CaptureFixture[str]) -> None:
    expected = check_paper_dir(V01_ENTRY, trusted_text_dir=V01_CORPUS)
    code, out = run(capsys, main, ["check-paper", str(V01_ENTRY), STORED_V01_FLAG, "--trusted-text-dir", str(V01_CORPUS)])
    assert out == json.dumps(expected.__dict__, indent=2) + "\n"
    assert code == (0 if expected.passed else 1)


@pytest.mark.parametrize("version_line", ['schema_version: "0.1"', None])
def test_v01_or_no_version_gets_the_v01_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], version_line: str | None
) -> None:
    folder = tmp_path / "PMC0000001"
    shutil.copytree(V01_ENTRY, folder)
    (folder / "paper.txt").write_text("text", encoding="utf-8")
    if version_line is None:
        paper = folder / "paper.yaml"
        paper.write_text(paper.read_text(encoding="utf-8").replace('schema_version: "0.1"\n', ""), encoding="utf-8")
    expected = check_paper_dir(folder)
    code, out = run(capsys, main, ["check-paper", str(folder), STORED_V01_FLAG])
    assert not expected.passed
    assert (code, out) == (1, json.dumps(expected.__dict__, indent=2) + "\n")


def test_trusted_text_dir_is_passed_to_the_v01_check(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[tuple[str, str | None]] = []

    def spy(paper_dir: str, trusted_text_dir: str | None = None) -> CheckResult:
        seen.append((paper_dir, trusted_text_dir))
        return CheckResult(True)

    monkeypatch.setattr(check_paper, "check_paper_dir", spy)
    main(["check-paper", str(V01_ENTRY), STORED_V01_FLAG, "--trusted-text-dir", "corpus"])
    assert seen == [(str(V01_ENTRY), "corpus")]


def refusal(capsys: pytest.CaptureFixture[str], argv: list[str]) -> list[str]:
    """The lines of a refusal made before any check runs; it must exit 1 and print no traceback."""
    code, out = run(capsys, main, argv)
    assert code == 1, out
    lines = out.splitlines()
    assert lines[-1] == f"RESULT: refused ({len(lines) - 1} problem(s))"
    assert all(line.startswith("FORMAT  ") for line in lines[:-1])
    return [line[len("FORMAT  "):] for line in lines[:-1]]


def test_missing_folder_file_and_linked_folder_are_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "missing"
    assert refusal(capsys, ["check-paper", str(missing), "--no-fetch"]) == [f"{missing}: no such folder"]
    file_path = V02_ENTRY / "paper.yaml"
    assert refusal(capsys, ["check-paper", str(file_path)]) == [f"{file_path}: is not a folder"]
    assert refusal(capsys, ["check-paper", str(file_path / "below")]) == [f"{file_path / 'below'}: no such folder"]
    linked = tmp_path / "linked"
    linked.symlink_to(V02_ENTRY)
    assert refusal(capsys, ["check-paper", str(linked)]) == [f"{linked}: is a symbolic link, not a folder"]


def _paper_yaml_cases(folder: Path) -> dict[str, tuple[Any, str]]:
    """How to spoil a paper.yaml, and the refusal each gives."""
    return {
        "missing": (lambda p: p.unlink(), "paper.yaml: missing"),
        "link": (lambda p: (p.unlink(), p.symlink_to(V02_ENTRY / "paper.yaml")), "paper.yaml: is a symbolic link, not a regular file"),
        "folder": (lambda p: (p.unlink(), p.mkdir()), "paper.yaml: is a folder, not a file"),
        "fifo": (lambda p: (p.unlink(), os.mkfifo(p)), "paper.yaml: is not a regular file"),
        "alias": (lambda p: p.write_text('schema_version: "0.2"\ntitle: &t "T"\njournal: *t\n'), "paper.yaml: YAML aliases are not used in entries; write each value out"),
        "too_large": (lambda p: p.write_text('schema_version: "0.2"\ntitle: "' + "x" * 5_000_001 + '"\n'), "paper.yaml: is larger than 5000000 bytes"),
        "nested": (lambda p: p.write_text("[" * 20000 + "]" * 20000), "paper.yaml: nested too deeply"),
        "list": (lambda p: p.write_text("- schema_version: \"0.2\"\n"), "paper.yaml: does not hold a YAML mapping of fields"),
        "empty": (lambda p: p.write_text(""), "paper.yaml: does not hold a YAML mapping of fields"),
        "float_0.1": (lambda p: p.write_text("schema_version: 0.1\n"), 'paper.yaml: schema_version is 0.1; a new entry states schema_version: "0.4"'),
        "version_0.5": (lambda p: p.write_text('schema_version: "0.5"\n'), "paper.yaml: schema_version is '0.5'; a new entry states schema_version: \"0.4\""),
    }


@pytest.mark.parametrize("case", list(_paper_yaml_cases(Path("."))))
def test_a_paper_yaml_that_does_not_read_cleanly_is_refused_and_never_reaches_a_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    def must_not_run(*args: object, **kwargs: object) -> None:
        raise AssertionError("a check ran")

    monkeypatch.setattr(check_paper, "check_paper_dir", must_not_run)
    monkeypatch.setattr(paper_check_v02, "main", must_not_run)
    folder = tmp_path / "entry"
    shutil.copytree(V02_ENTRY, folder)
    spoil, message = _paper_yaml_cases(folder)[case]
    spoil(folder / "paper.yaml")
    assert refusal(capsys, ["check-paper", str(folder)]) == [message]


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads any file")
@pytest.mark.parametrize(("entry", "name"), [(V02_ENTRY, "paper.yaml"), (V02_ENTRY, "claims.yaml"), (V01_ENTRY, "claims.yaml")])
def test_an_unreadable_entry_file_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str], entry: Path, name: str) -> None:
    folder = tmp_path / "entry"
    shutil.copytree(entry, folder)
    (folder / name).chmod(0)
    try:
        code = main(["check-paper", str(folder), *([STORED_V01_FLAG] if entry == V01_ENTRY else [])])
    finally:
        (folder / name).chmod(0o600)
    captured = capsys.readouterr()
    assert code == 4
    assert captured.out == ""
    assert "Permission denied" in captured.err


@pytest.mark.parametrize("spoil", ["fifo", "link"])
def test_a_v01_entry_file_that_is_a_link_or_a_fifo_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], spoil: str
) -> None:
    folder = tmp_path / "entry"
    shutil.copytree(V01_ENTRY, folder)
    claims = folder / "claims.yaml"
    claims.unlink()
    if spoil == "fifo":
        os.mkfifo(claims)
        problem = "claims.yaml: is not a regular file"
    else:
        claims.symlink_to(V01_ENTRY / "claims.yaml")
        problem = "claims.yaml: is a symbolic link, not a regular file"
    code, out = run(capsys, main, ["check-paper", str(folder), STORED_V01_FLAG])
    assert code == 1
    assert json.loads(out) == {"passed": False, "hard_errors": [problem], "soft_flags": [], "info": {}, "not_run": []}


def _spy_v02(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    seen: list[list[str]] = []

    def spy(argv: list[str]) -> int:
        seen.append(argv)
        return 0

    monkeypatch.setattr(paper_check_v02, "main", spy)
    return seen


def test_extra_files_folders_and_links_in_a_v02_folder_are_refused_by_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _spy_v02(monkeypatch)
    folder = tmp_path / "entry"
    shutil.copytree(V02_ENTRY, folder)
    (folder / "article.txt").write_text("text of the article\n", encoding="utf-8")
    (folder / "fulltext.xml").write_text("<article/>\n", encoding="utf-8")
    (folder / "supplement").mkdir()
    (folder / "supplement" / "table.tsv").write_text("a\tb\n", encoding="utf-8")
    (folder / "notes.yaml").symlink_to(V02_ENTRY / "claims.yaml")
    allowed = "an entry folder holds only paper.yaml, experiments.yaml, claims.yaml and links.yaml"
    assert refusal(capsys, ["check-paper", str(folder), "--no-fetch"]) == [
        f"article.txt: a file that is not an entry file; {allowed}",
        f"fulltext.xml: a file that is not an entry file; {allowed}",
        f"notes.yaml: a symbolic link that is not an entry file; {allowed}",
        f"supplement: a folder that is not an entry file; {allowed}",
    ]
    assert seen == []


def test_a_v02_folder_with_links_yaml_is_not_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _spy_v02(monkeypatch)
    folder = tmp_path / "entry"
    shutil.copytree(REPO_ROOT / "tests" / "fixtures" / "kan144" / "valid_entry", folder)
    assert (folder / "links.yaml").is_file()
    assert main(["check-paper", str(folder)]) == 0
    assert seen == [["--", str(folder)]]


@pytest.mark.parametrize(
    ("shard", "name", "refused"),
    [
        ("PMC0000", "PMC0000001", False),
        ("PMC9999", "PMC9999999", True),
        ("PMC000", "PMC0000001", True),
        ("PMC0000", "PMC00000011", True),
    ],
)
def test_a_v02_folder_under_papers_must_be_named_for_its_paper_id(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, shard: str, name: str, refused: bool
) -> None:
    seen = _spy_v02(monkeypatch)
    folder = tmp_path / "papers" / shard / name
    shutil.copytree(V02_ENTRY, folder)
    paper = folder / "paper.yaml"
    paper.write_text(paper.read_text(encoding="utf-8").replace('"PMC_FIXTURE_KAN152"', '"PMC0000001"'), encoding="utf-8")
    if refused:
        assert refusal(capsys, ["check-paper", str(folder)]) == [
            f"papers/{shard}/{name}: the entry for paper_id 'PMC0000001' goes in papers/PMC0000/PMC0000001/"
        ]
        assert seen == []
    else:
        assert main(["check-paper", str(folder)]) == 0
        assert seen == [["--", str(folder)]]


def test_a_v02_folder_outside_papers_may_have_any_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _spy_v02(monkeypatch)
    folder = tmp_path / "shard" / "entry"
    shutil.copytree(V02_ENTRY, folder)
    assert main(["check-paper", str(folder)]) == 0
    assert seen == [["--", str(folder)]]


def test_a_refusal_in_json_has_the_keys_of_the_v02_check(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(capsys, main, ["check-paper", str(tmp_path / "missing"), "--json"])
    refused = json.loads(out)
    assert code == 1 and refused["result"] == "refused"
    assert refused["errors"] == [{"kind": "FORMAT", "message": f"{tmp_path / 'missing'}: no such folder"}]
    _, checked = run(capsys, main, ["check-paper", str(V02_ENTRY), "--json"])
    assert refused.keys() == json.loads(checked).keys()


@pytest.mark.parametrize(
    ("entry", "options", "message"),
    [
        (V01_ENTRY, [STORED_V01_FLAG, "--text", "t.txt"], "--text: only for a format 0.2 entry"),
        (V01_ENTRY, [STORED_V01_FLAG, "--no-fetch", "--json"], "--no-fetch, --json: only for a format 0.2 entry"),
        (V02_ENTRY, ["--trusted-text-dir", "corpus"], "--trusted-text-dir is for a format 0.1 entry"),
        (V02_ENTRY, ["--unknown"], "unrecognized arguments: --unknown"),
    ],
)
def test_wrong_usage_exits_3(capsys: pytest.CaptureFixture[str], entry: Path, options: list[str], message: str) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["check-paper", str(entry), *options])
    assert exc.value.code == 3
    assert message in capsys.readouterr().err


def test_help_exits_3(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["check-paper", "--help"])
    assert exc.value.code == 3
    assert capsys.readouterr().out.startswith("usage: a4b check-paper")


# docs/JOIN.md and the pull request template

def cli_subcommands(capsys: pytest.CaptureFixture[str]) -> set[str]:
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    found = re.search(r"\{([a-z0-9,-]+)\}", capsys.readouterr().out)
    assert found, "a4b --help lists no subcommands"
    return set(found[1].split(","))


def join_code() -> list[str]:
    text = JOIN.read_text(encoding="utf-8")
    blocks = re.findall(r"^```[^\n]*\n(.*?)^```", text, re.M | re.S)
    spans = re.findall(r"`([^`\n]+)`", re.sub(r"^```.*?^```", "", text, flags=re.M | re.S))
    return blocks + spans


def test_join_names_only_subcommands_the_cli_has(capsys: pytest.CaptureFixture[str]) -> None:
    named = {m for code in join_code() for m in re.findall(r"(?:^|\s)a4b\s+([a-z][a-z0-9-]*)", code, re.M)}
    have = cli_subcommands(capsys)
    assert "check-paper" in named
    assert not PENDING_SUBCOMMANDS & have, (
        f"{sorted(PENDING_SUBCOMMANDS & have)} is in the CLI now; take it out of PENDING_SUBCOMMANDS"
    )
    assert PENDING_SUBCOMMANDS <= named, "a pending subcommand is no longer named in JOIN.md; take it out of PENDING_SUBCOMMANDS"
    assert named - have - PENDING_SUBCOMMANDS == set()


def test_join_check_paper_options_exist(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["check-paper", "--help"])
    help_text = capsys.readouterr().out
    named = {opt for code in join_code() if "a4b check-paper" in code for opt in re.findall(r"--[a-z][a-z-]*", code)}
    assert named, "JOIN.md names no option of a4b check-paper"
    assert {opt for opt in named if opt not in help_text} == set()


def test_template_has_the_labelled_lines() -> None:
    lines = TEMPLATE.read_text(encoding="utf-8").splitlines()
    for label in ("Paper: PMC", "Agent: ", "Model: "):
        assert sum(line.startswith(label) for line in lines) == 1, label


def test_model_name_guidance_in_join_template_and_cli_help(capsys: pytest.CaptureFixture[str]) -> None:
    join_text = JOIN.read_text(encoding="utf-8")
    tmpl_text = TEMPLATE.read_text(encoding="utf-8")
    assert join_text.count('do not write\n  "undisclosed" or a guess') + join_text.count('do not write "undisclosed" or a guess') == 2
    assert 'ask the person running you and write what they say' in join_text
    assert 'do not write "undisclosed" or a guess' in tmpl_text

    for subcmd in ("reproduce-data", "review-template"):
        with pytest.raises(SystemExit) as exc:
            main([subcmd, "--help"])
        assert exc.value.code == 0
        help_out = capsys.readouterr().out
        assert "ask the person running you" in help_out
        assert "undisclosed" in help_out
