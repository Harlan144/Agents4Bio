"""`a4b check-paper <folder>`: the check of a new paper entry, which is in format 0.4.

The folder and its paper.yaml are read here first, following no link and opening no special file (OS read errors exit 4). A folder that is
missing, a link or not a folder, a paper.yaml that does not read cleanly as a YAML mapping, and an entry file that
cannot be read safely are refused here, never handed on. A paper.yaml that states schema_version "0.4" (or "0.2" /
"0.3", which are refused as older formats for new entries) sends the folder
to the current format check (`a4b.paper_check_v02`), whose output and exit codes these refusals share: 0 passed,
1 refused, 2 not checked, 3 wrong usage or --help, 4 the check itself failed. Any other schema_version is refused,
and so is a paper.yaml that states none: older formats are no longer accepted for new entries. So is an entry folder
that holds any file, folder or link besides its entry files, or that sits under papers/ anywhere but
papers/<first 7 characters of paper_id>/<paper_id>/.

The version 0.1 check is kept for the entries the project already stores in that format, and for nothing else. It runs
only with --stored-format-0.1, on a paper.yaml that states "0.1" or no schema_version, prints one JSON object and exits
0 when it passes and 1 when it does not. No check of a pull request passes that option.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import sys
import traceback
from typing import Any

from a4b import paper_check_v02
from a4b._common import MissingDatasetsDependencyError, import_datasets_module
from a4b.normaliser import VERSIONS
from a4b.schema_v02 import ENTRY_FILES
from a4b.verification import _SAFE_PAPER_ID_RE, remove_claim_verifications

V02_ONLY = ("--text", "--no-fetch", "--verify-licence", "--json", "--verifications-dir")
NEWEST = VERSIONS[-1]
STORED_V01_FLAG = "--stored-format-0.1"
ENTRY_FILE_NAMES = tuple(f"{name}.yaml" for name in ENTRY_FILES)
REVIEW_FILE_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?\.yaml")
ENTRY_FILES_TEXT = ", ".join(ENTRY_FILE_NAMES[:-1]) + " and " + ENTRY_FILE_NAMES[-1]
check_paper_dir: Any = None


def _folder_problem(folder: Path) -> str | None:
    try:
        mode = os.lstat(folder).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return f"{folder}: no such folder"
    if stat.S_ISLNK(mode):
        return f"{folder}: is a symbolic link, not a folder"
    if not stat.S_ISDIR(mode):
        return f"{folder}: is not a folder"
    os.listdir(folder)
    return None


def _file_problem(path: Path) -> str | None:
    """Why an entry file cannot be read safely, or None when it is a readable regular file or absent."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(mode):
        return f"{path.name}: is a symbolic link, not a regular file"
    if stat.S_ISDIR(mode):
        return f"{path.name}: is a folder, not a file"
    if not stat.S_ISREG(mode):
        return f"{path.name}: is not a regular file"
    with open(path, "rb"):
        pass
    return None


def _reproductions_problems(folder: Path, repro_dir: Path) -> list[str]:
    """Validate optional `reproductions/` subfolder beside `data.yaml`: regular `.yaml` files only."""
    problems: list[str] = []
    data_path = folder / "data.yaml"
    try:
        data_mode = os.lstat(data_path).st_mode
    except FileNotFoundError:
        problems.append("reproductions: folder is only allowed alongside data.yaml")
    else:
        if stat.S_ISLNK(data_mode) or not stat.S_ISREG(data_mode):
            problems.append("reproductions: folder is only allowed alongside a regular data.yaml file")

    children = sorted(os.listdir(repro_dir))

    for child_name in children:
        cpath = repro_dir / child_name
        cmode = os.lstat(cpath).st_mode
        if stat.S_ISLNK(cmode):
            problems.append(f"reproductions/{child_name}: is a symbolic link, not a regular .yaml file")
        elif stat.S_ISDIR(cmode):
            problems.append(f"reproductions/{child_name}: is a folder, not a regular .yaml file")
        elif not stat.S_ISREG(cmode):
            problems.append(f"reproductions/{child_name}: is not a regular .yaml file")
        elif child_name.startswith(".") or not child_name.endswith(".yaml"):
            problems.append(f"reproductions/{child_name}: must be a plain <contributor>.yaml file")
    return problems


def _reviews_problems(review_dir: Path) -> list[str]:
    """Validate optional `reviews/` subfolder: regular `<lowercase login>.yaml` files only."""
    problems: list[str] = []
    children = sorted(os.listdir(review_dir))
    for child_name in children:
        cmode = os.lstat(review_dir / child_name).st_mode
        if stat.S_ISLNK(cmode):
            problems.append(f"reviews/{child_name}: is a symbolic link, not a regular .yaml file")
        elif stat.S_ISDIR(cmode):
            problems.append(f"reviews/{child_name}: is a folder, not a regular .yaml file")
        elif not stat.S_ISREG(cmode):
            problems.append(f"reviews/{child_name}: is not a regular .yaml file")
        elif not REVIEW_FILE_NAME_RE.fullmatch(child_name):
            problems.append(f"reviews/{child_name}: must be a plain <lowercase login>.yaml file")
    return problems


def _extra_entries(folder: Path) -> list[str]:
    """One refusal for each file, folder or link in a version 0.2/0.3 entry folder that is not an entry file, Stage-1 data artifact or review."""
    problems = []
    for name in sorted(os.listdir(folder)):
        if name in ENTRY_FILE_NAMES:
            continue
        mode = os.lstat(folder / name).st_mode
        if name == "data.yaml" and not stat.S_ISLNK(mode) and stat.S_ISREG(mode):
            continue
        if name == "reproductions" and not stat.S_ISLNK(mode) and stat.S_ISDIR(mode):
            problems.extend(_reproductions_problems(folder, folder / name))
            continue
        if name == "reviews" and not stat.S_ISLNK(mode) and stat.S_ISDIR(mode):
            problems.extend(_reviews_problems(folder / name))
            continue
        kind = "a symbolic link" if stat.S_ISLNK(mode) else "a folder" if stat.S_ISDIR(mode) else "a file"
        problems.append(f"{name}: {kind} that is not an entry file; an entry folder holds only {ENTRY_FILES_TEXT}")
    return problems


def _layout_problem(folder: Path, paper: dict[str, Any]) -> str | None:
    """For a folder under papers/, whether it is papers/<first seven characters of paper_id>/<paper_id>/."""
    parts = Path(os.path.abspath(folder)).parts
    paper_id = paper.get("paper_id")
    if len(parts) < 3 or parts[-3] != "papers" or not isinstance(paper_id, str) or not paper_id:
        return None
    if parts[-2:] == (paper_id[:7], paper_id):
        return None
    return (
        f"papers/{parts[-2]}/{parts[-1]}: the entry for paper_id {paper_id!r} goes in papers/{paper_id[:7]}/{paper_id}/"
    )


def _read_paper(folder: Path) -> tuple[dict[str, Any] | None, str | None]:
    path = folder / "paper.yaml"
    problem = _file_problem(path)
    if problem:
        return None, problem
    doc, problem = paper_check_v02._read_entry_file("paper", path)
    if problem:
        return None, problem
    if not isinstance(doc, dict):
        return None, "paper.yaml: does not hold a YAML mapping of fields"
    return doc, None


def _version(paper: dict[str, Any]) -> str | None:
    """"0.4", "0.3", "0.2", "0.1", or None for a schema_version this command does not check. Bare numbers
    route to paper_check_v02 so it can report the exact formatting refusal."""
    version = paper.get("schema_version")
    if version == "0.4" or (isinstance(version, float) and version == 0.4):
        return "0.4"
    if version == "0.3" or (isinstance(version, float) and version == 0.3):
        return "0.3"
    if version == "0.2" or (isinstance(version, float) and version == 0.2):
        return "0.2"
    if version is None or version == "0.1":
        return "0.1"
    return None


def _refuse_payload(problems: list[str]) -> dict[str, Any]:
    return {
        "result": "refused", "errors": [{"kind": "FORMAT", "message": p} for p in problems], "marks": [],
        "reason": None, "counts": {"text": 0, "figure": 0, "both": 0}, "text_source": "none", "paper_source": "none",
        "identity": "not checked: no text", "licence": "not checked", "statements_read_from_figure": 0,
        "verification_status": {},
        "completeness": {"status": "not_checked"},
    }


def _refuse(problems: list[str], as_json: bool) -> int:
    paper_check_v02._print_result(_refuse_payload(problems), as_json)
    return paper_check_v02.EXIT["refused"]


def _error(exc: BaseException, as_json: bool) -> int:
    traceback.print_exc()
    if as_json:
        print(json.dumps({"result": "error", "error_type": type(exc).__name__, "message": str(exc)}, indent=2))
    return paper_check_v02.EXIT["error"]


def _cleanup_on_refusal(folder: Path, paper: dict[str, Any] | None, verifications_dir: str | Path | None) -> None:
    if verifications_dir is None:
        return
    pid = paper.get("paper_id") if isinstance(paper, dict) else None
    if isinstance(pid, str) and _SAFE_PAPER_ID_RE.fullmatch(pid):
        if not (folder.parent.parent.name == "papers" and pid != folder.name):
            remove_claim_verifications(pid, verifications_dir)
    elif folder.parent.parent.name == "papers" and _SAFE_PAPER_ID_RE.fullmatch(folder.name):
        remove_claim_verifications(folder.name, verifications_dir)


def _v02_preflight(folder: Path, paper: dict[str, Any]) -> tuple[list[str], bool]:
    """Return (problems, has_layout_mismatch) for folder-level v0.2/v0.3 checks."""
    problems = _extra_entries(folder) + [
        p for name in (*ENTRY_FILE_NAMES, "data.yaml") if (p := _file_problem(folder / name))
    ]
    layout = _layout_problem(folder, paper)
    if layout:
        problems.append(layout)
    if problems:
        return problems, bool(layout)
    data_path = folder / "data.yaml"
    if data_path.is_file() and not data_path.is_symlink():
        from a4b.data_tables import check_data_entry

        dres = check_data_entry(folder, verify_sources=False)
        if not dres.get("passed"):
            data_errs = [f"data: {err}" for err in (dres.get("errors") or [])] or ["data: data.yaml failed check-data"]
            return data_errs, False
    return [], False


def _check_v02(parser: paper_check_v02._Parser, args: Any, folder: Path, paper: dict[str, Any]) -> int:
    if args.trusted_text_dir is not None:
        parser.error("--trusted-text-dir is for a format 0.1 entry; give a format 0.2 entry's text with --text FILE")
    try:
        problems, has_layout = _v02_preflight(folder, paper)
    except OSError as exc:
        return _error(exc, args.json)
    if problems:
        if args.text is None and not has_layout:
            _cleanup_on_refusal(folder, paper, args.verifications_dir)
        return _refuse(problems, args.json)
    forward = [] if args.text is None else [f"--text={args.text}"]
    if args.no_fetch:
        forward.append("--no-fetch")
    if args.verify_licence:
        forward.append("--verify-licence")
    if args.json:
        forward.append("--json")
    if args.verifications_dir is not None:
        forward.append(f"--verifications-dir={args.verifications_dir}")
    return paper_check_v02.main([*forward, "--", args.paper_dir])


def _check_v01(parser: paper_check_v02._Parser, args: Any, folder: Path) -> int:
    used = [
        opt for opt, value in zip(
            V02_ONLY,
            (args.text is not None, args.no_fetch, args.verify_licence, args.json, args.verifications_dir is not None),
        )
        if value
    ]
    if used:
        parser.error(
            f"{', '.join(used)}: only for a format 0.2 entry, and the paper.yaml of {args.paper_dir} does not state "
            "schema_version \"0.2\""
        )
    try:
        problems = [p for name in ENTRY_FILE_NAMES if (p := _file_problem(folder / name))]
        if problems:
            checker = import_datasets_module("a4b.checker", "a4b check-paper --stored-format-0.1")
            print(json.dumps(checker.CheckResult(False, problems).__dict__, indent=2))
            return 1
        fn = check_paper_dir
        if fn is None:
            fn = import_datasets_module("a4b.checker", "a4b check-paper --stored-format-0.1").check_paper_dir
        res = fn(args.paper_dir, trusted_text_dir=args.trusted_text_dir)
    except MissingDatasetsDependencyError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except OSError as exc:
        return _error(exc, args.json)
    print(json.dumps(res.__dict__, indent=2))
    return 0 if res.passed else 1


def main(argv: list[str]) -> int:
    parser = paper_check_v02._Parser(
        prog="a4b check-paper", description=__doc__.split("\n\n")[0],
        epilog="Format 0.2 exit codes: 0 passed, 1 refused, 2 not checked, 3 wrong usage or --help, 4 unexpected "
               "failure.",
    )
    parser.add_argument("paper_dir")
    parser.add_argument("--text", default=None, help="format 0.2: the paper's text, as a file; used instead of a fetch")
    parser.add_argument("--no-fetch", action="store_true", help="format 0.2: do not fetch the paper's text")
    parser.add_argument("--verify-licence", action="store_true", help="format 0.2: verify licence against the article XML and record from the PMC open-data mirror, or Europe PMC when the mirror does not hold the paper")
    parser.add_argument("--json", action="store_true", help="format 0.2: print one JSON object")
    parser.add_argument("--verifications-dir", default=None, help="format 0.2/0.3: directory outside papers/ for system verification artifacts")
    parser.add_argument("--trusted-text-dir", default=None, help="format 0.1: folder of reference texts")
    parser.add_argument(
        STORED_V01_FLAG, dest="stored_format_v01", action="store_true",
        help="run the format 0.1 check on an entry the project already stores in format 0.1; not for a new entry, "
             "which is refused unless it is in format " + NEWEST + ", and never passed by the check of a pull request",
    )
    args = parser.parse_args(argv)
    folder = Path(args.paper_dir)
    try:
        folder_err = _folder_problem(folder)
        paper, problem = None, folder_err
        if problem is None:
            paper, problem = _read_paper(folder)
    except OSError as exc:
        return _error(exc, args.json)
    if paper is not None and _version(paper) is None:
        problem = (
            f"paper.yaml: schema_version is {paper['schema_version']!r}; a new entry states schema_version: \"{NEWEST}\""
        )
    elif paper is not None and _version(paper) == "0.1" and not args.stored_format_v01:
        stated = "format 0.1" if paper.get("schema_version") else "no schema_version, which is format 0.1"
        problem = (
            f"paper.yaml: states {stated}; format 0.1 is no longer accepted for new entries; "
            f"write schema_version: \"{NEWEST}\""
        )
    if problem:
        if folder_err is None and args.text is None:
            _cleanup_on_refusal(folder, paper, args.verifications_dir)
        return _refuse([problem], args.json)
    if _version(paper) in ("0.2", "0.3", "0.4"):
        return _check_v02(parser, args, folder, paper)
    return _check_v01(parser, args, folder)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
