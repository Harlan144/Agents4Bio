"""Retry-safe, idempotent pull request submission (`a4b submit`, KAN-223)."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from typing import Any, Callable
import unicodedata

import yaml

from a4b import check_paper
from a4b.paper_check_v02 import MAX_ENTRY_FILE_BYTES, _AliasUsed, _NoAliasLoader

PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*$")
PAPER_PATH_RE = re.compile(r"^papers/([^/]+)/(PMC[0-9]{1,12})(?:/.*)?$")
PR_URL_NUM_RE = re.compile(r"/pull/([1-9][0-9]*)\b")
_UPDATE_BRANCH_COMMENT_RE = re.compile(
    r"(?:"
    r"gh\s+pr\s+update-branch"
    r"|behind_main_403"
    r"|update\s+(?:this\s+)?branch"
    r"|behind\s+[`'\"]?main[`'\"]?"
    r"|sync\s+with\s+[`'\"]?main[`'\"]?"
    r"|needs?\s+(?:a\s+)?branch\s+update"
    r"|out[- ]of[- ]date\s+with\s+(?:the\s+)?base"
    r")",
    re.IGNORECASE,
)

MAX_TITLE_CHARS = 240
MAX_PR_BODY_CHARS = 65_536
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BASE_DELAY_S = 1.0
DEFAULT_MAX_DELAY_S = 8.0
CMD_TIMEOUT_S = 60.0

_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Zl", "Zp", "Cn"})
_PR_VIEW_FIELDS = "number,url,state,isDraft,title,body,mergeStateStatus,headRefName,baseRefName,comments"


class SubmitError(RuntimeError):
    """Raised when submission validation or a git/gh operation fails."""

    def __init__(self, message: str, *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def _has_forbidden_chars(text: str, *, allow_newlines: bool = False) -> bool:
    for ch in text:
        if ch in ("\n", "\r"):
            if not allow_newlines:
                return True
            continue
        if ch == "\t":
            if not allow_newlines:
                return True
            continue
        cp = ord(ch)
        if cp < 32 or cp == 127:
            return True
        if unicodedata.category(ch) in _FORBIDDEN_CATEGORIES:
            return True
    return False


def _validate_single_line(value: Any, label: str, *, max_len: int | None = None) -> str:
    if not isinstance(value, str):
        raise SubmitError(f"{label} is required and must be a string")
    if _has_forbidden_chars(value, allow_newlines=False):
        raise SubmitError(f"{label} must not contain newlines, tabs, or control characters")
    cleaned = value.strip()
    if not cleaned:
        raise SubmitError(f"{label} must not be empty")
    if max_len is not None and len(cleaned) > max_len:
        raise SubmitError(f"{label} length {len(cleaned)} exceeds {max_len}-char limit")
    return cleaned


def validate_paper_id(value: Any) -> str:
    cleaned = _validate_single_line(value, "paper_id")
    if not PMCID_RE.fullmatch(cleaned):
        raise SubmitError(f"paper_id must match PMC<digits>, got {cleaned!r}")
    return cleaned


def validate_repo(value: Any) -> str:
    cleaned = _validate_single_line(value, "repo")
    if not REPO_RE.fullmatch(cleaned):
        raise SubmitError(f"repo must match OWNER/REPO, got {cleaned!r}")
    owner, repo = cleaned.split("/", 1)
    if owner in (".", "..") or repo in (".", "..") or owner.startswith(("-", ".")) or repo.startswith(("-", ".")):
        raise SubmitError(f"repo must match OWNER/REPO, got {cleaned!r}")
    return cleaned


def _validate_ref_arg(value: Any, label: str) -> str:
    cleaned = _validate_single_line(value, label)
    if cleaned.startswith("-"):
        raise SubmitError(f"{label} must not start with '-': {cleaned!r}")
    return cleaned


def format_pr_body(paper_id: str, agent: str, model: str, *, playbook: str | None = None) -> str:
    """Format PR description with Paper:, Agent:, Model:, and optional Playbook: on separate clean lines."""
    pid = validate_paper_id(paper_id)
    clean_agent = _validate_single_line(agent, "agent")
    clean_model = _validate_single_line(model, "model")
    lines = [f"Paper: {pid}", f"Agent: {clean_agent}", f"Model: {clean_model}"]
    if playbook is not None:
        lines.append(f"Playbook: {_validate_single_line(playbook, 'playbook', max_len=500)}")
    body = "\n".join(lines) + "\n"
    if len(body) > MAX_PR_BODY_CHARS:
        raise SubmitError(f"PR body length {len(body)} exceeds {MAX_PR_BODY_CHARS}-char limit")
    return body


def _extract_playbook_line(body: Any) -> str | None:
    """Extract a valid single-line `Playbook:` stamp from an existing PR body if present."""
    if not isinstance(body, str):
        return None
    m = re.search(r"(?im)^[ \t]*Playbook:[ \t]*([^\r\n]+)$", body)
    if not m:
        return None
    val = m.group(1).strip()
    if not val or len(val) > 500 or _has_forbidden_chars(val, allow_newlines=False):
        return None
    return val


def format_pr_title(
    paper_id: str,
    *,
    title: str | None = None,
    paper_doc: dict[str, Any] | None = None,
) -> str:
    """Resolve and validate a single-line PR title."""
    pid = validate_paper_id(paper_id)
    if title is not None:
        return _validate_single_line(title, "title", max_len=MAX_TITLE_CHARS)
    raw_title = paper_doc.get("title") if isinstance(paper_doc, dict) else None
    if isinstance(raw_title, str) and raw_title.strip():
        if _has_forbidden_chars(raw_title, allow_newlines=True):
            raise SubmitError("paper.yaml title contains forbidden control characters")
        collapsed = " ".join(raw_title.split())
        full = f"{pid}: {collapsed}"
        if len(full) > MAX_TITLE_CHARS:
            return full[: MAX_TITLE_CHARS - 3].rstrip() + "..."
        return full
    return f"{pid}: paper entry"


def _check_dir_no_symlinks(paper_dir: Path, anchors: tuple[Path, ...]) -> None:
    """Reject symlinked paper_dir or symlinked intermediate parents under papers_root/repo_root."""
    for anchor in anchors:
        try:
            rel = paper_dir.relative_to(anchor)
        except ValueError:
            continue
        cur = anchor
        for part in rel.parts:
            cur = cur / part
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                break
            except OSError as exc:
                raise SubmitError(f"cannot stat {cur}: {exc}") from exc
            if stat.S_ISLNK(st.st_mode):
                raise SubmitError(f"{cur} must not be a symbolic link")
            if not stat.S_ISDIR(st.st_mode):
                raise SubmitError(f"{cur} must be a directory")

    try:
        st = os.lstat(paper_dir)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SubmitError(f"cannot stat {paper_dir}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise SubmitError(f"{paper_dir} must not be a symbolic link")
    if not stat.S_ISDIR(st.st_mode):
        raise SubmitError(f"{paper_dir} must be a directory")


def _read_paper_yaml(paper_dir: Path, *, anchors: tuple[Path, ...] = ()) -> dict[str, Any] | None:
    _check_dir_no_symlinks(paper_dir, anchors)
    path = paper_dir / "paper.yaml"
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SubmitError(f"cannot stat {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise SubmitError(f"{path} must be a regular file, not a symlink or directory")
    if st.st_size > MAX_ENTRY_FILE_BYTES:
        raise SubmitError(f"{path} exceeds {MAX_ENTRY_FILE_BYTES}-byte size limit")
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SubmitError(f"cannot read {path}: {exc}") from exc
    try:
        doc = yaml.load(raw, Loader=_NoAliasLoader)
    except (yaml.YAMLError, _AliasUsed, RecursionError, ValueError) as exc:
        detail = str(exc) or type(exc).__name__
        raise SubmitError(f"invalid YAML in {path}: {detail}") from exc
    if not isinstance(doc, dict):
        raise SubmitError(f"{path} must contain a YAML mapping")
    return doc


def _run_git_once(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
            timeout=CMD_TIMEOUT_S,
        )
    except FileNotFoundError as exc:
        raise SubmitError("required command not found: git") from exc
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise SubmitError(f"git {' '.join(args)} failed: {exc}") from exc


def detect_changed_paper_dir(repo_root: Path) -> Path:
    """Detect a single changed paper folder from `git status --porcelain -uall -z`."""
    proc = _run_git_once(["status", "--porcelain", "-uall", "-z"], repo_root)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise SubmitError(f"git status failed: {err}")

    tokens = proc.stdout.split("\0")
    folders: set[str] = set()
    idx = 0
    while idx < len(tokens):
        rec = tokens[idx]
        if not rec:
            break
        if len(rec) < 4 or rec[2] != " ":
            raise SubmitError(f"unexpected git status entry: {rec!r}")
        status = rec[:2]
        path = rec[3:]
        idx += 2 if ("R" in status or "C" in status) else 1
        m = PAPER_PATH_RE.match(path)
        if m:
            shard, pmcid = m.group(1), m.group(2)
            if shard != pmcid[:7]:
                raise SubmitError(
                    f"changed path {path!r} uses shard {shard!r}, expected {pmcid[:7]!r} for {pmcid}"
                )
            folders.add(f"papers/{shard}/{pmcid}")

    if not folders:
        raise SubmitError(
            "no changed paper directory under papers/<shard>/PMC<id> in git status; pass path or --paper"
        )
    if len(folders) > 1:
        raise SubmitError(
            f"multiple changed paper directories in git status ({', '.join(sorted(folders))}); "
            "pass path or --paper"
        )
    return repo_root / next(iter(folders))


def _resolve_paper_context(
    *,
    target: str | None,
    paper_flag: str | None,
    papers_root: str | Path,
    repo_root: Path,
    agent: str | None,
    model: str | None,
    title: str | None,
) -> tuple[Path, str, str, str, str]:
    if target is not None and paper_flag is not None and target != paper_flag:
        raise SubmitError("pass either positional paper path/ID or --paper, not two different values")

    raw = paper_flag if paper_flag is not None else target
    explicit_pmcid: str | None = None
    base_root = Path(papers_root)
    if not base_root.is_absolute():
        base_root = repo_root / base_root
    if raw is not None:
        cleaned_raw = _validate_single_line(raw, "paper")
        if PMCID_RE.fullmatch(cleaned_raw):
            explicit_pmcid = cleaned_raw
            paper_dir = base_root / cleaned_raw[:7] / cleaned_raw
        else:
            p = Path(cleaned_raw)
            paper_dir = p if p.is_absolute() else (repo_root / p)
    else:
        paper_dir = detect_changed_paper_dir(repo_root)

    paper_doc = _read_paper_yaml(paper_dir, anchors=(base_root, repo_root))
    yaml_paper_id = paper_doc.get("paper_id") if paper_doc else None
    yaml_pmcid = paper_doc.get("pmcid") if paper_doc else None
    if yaml_paper_id is not None and yaml_pmcid is not None and yaml_paper_id != yaml_pmcid:
        raise SubmitError(f"paper.yaml paper_id ({yaml_paper_id!r}) does not match pmcid ({yaml_pmcid!r})")

    doc_id = yaml_paper_id if yaml_paper_id is not None else yaml_pmcid
    if explicit_pmcid is not None and doc_id is not None and explicit_pmcid != doc_id:
        raise SubmitError(f"specified paper {explicit_pmcid!r} does not match paper.yaml paper_id {doc_id!r}")

    fallback_id = paper_dir.name if PMCID_RE.fullmatch(paper_dir.name) else None
    paper_id = validate_paper_id(explicit_pmcid or doc_id or fallback_id)

    prov: Any = paper_doc.get("provenance") if paper_doc else None
    if prov is not None and not isinstance(prov, dict):
        raise SubmitError("paper.yaml provenance must be a mapping")

    raw_agent = agent if agent is not None else (prov.get("agent") if isinstance(prov, dict) else None)
    raw_model = model if model is not None else (prov.get("model") if isinstance(prov, dict) else None)
    clean_agent = _validate_single_line(raw_agent, "agent")
    clean_model = _validate_single_line(raw_model, "model")

    resolved_title = format_pr_title(paper_id, title=title, paper_doc=paper_doc)
    resolved_body = format_pr_body(paper_id, clean_agent, clean_model)
    return paper_dir, paper_id, resolved_title, resolved_body, clean_agent


def _classify_cmd_failure(cmd: list[str], stderr: str, stdout: str) -> str | None:
    msg = f"{stderr}\n{stdout}".lower()
    if cmd[:3] == ["gh", "pr", "view"]:
        if (
            "no pull requests found" in msg
            or "no open pull requests" in msg
            or "could not find pull request" in msg
        ):
            return "no_pr"
    if cmd[:3] == ["gh", "pr", "create"] and "already exists" in msg:
        return "already_exists"
    if cmd[:3] == ["gh", "pr", "update-branch"]:
        if "already up to date" in msg or "already up-to-date" in msg or "is up to date" in msg:
            return "already_up_to_date"
        if any(tok in msg for tok in ("conflict", "cannot be cleanly merged", "merge conflict", "dirty")):
            return "conflict"

    permanent_markers = (
        "non-fast-forward",
        "authentication failed",
        "could not read username",
        "permission denied",
        "not logged into",
        "gh auth login",
        "unknown flag",
        "unknown command",
        "invalid argument",
        "http 401",
        "http 403",
        "http 404",
        "404 not found",
        "does not appear to be a git repository",
    )
    if any(tok in msg for tok in permanent_markers):
        return "permanent"
    return None


def _run_cmd_with_retry(
    cmd: list[str],
    *,
    cwd: Path,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    base_delay: float = DEFAULT_BASE_DELAY_S,
    max_delay: float = DEFAULT_MAX_DELAY_S,
) -> tuple[subprocess.CompletedProcess[str], str | None]:
    if max_attempts < 1:
        raise ValueError(f"max_attempts must be >= 1, got {max_attempts}")

    last_err = ""
    for attempt in range(max_attempts):
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                check=False,
                timeout=CMD_TIMEOUT_S,
            )
        except FileNotFoundError as exc:
            raise SubmitError(f"required command not found: {cmd[0]}") from exc
        except (subprocess.TimeoutExpired, OSError) as exc:
            last_err = str(exc)
            if attempt + 1 < max_attempts:
                time.sleep(min(max_delay, base_delay * (2**attempt)))
                continue
            raise SubmitError(f"{' '.join(cmd)} failed after {max_attempts} attempt(s): {last_err}") from exc

        if proc.returncode == 0:
            if cmd[:3] == ["gh", "pr", "update-branch"]:
                msg = f"{proc.stderr or ''}\n{proc.stdout or ''}".lower()
                if "already up to date" in msg or "already up-to-date" in msg or "is up to date" in msg:
                    return proc, "already_up_to_date"
            return proc, None

        stderr = proc.stderr or ""
        stdout = proc.stdout or ""
        detail = stderr.strip() or stdout.strip() or f"exit code {proc.returncode}"
        kind = _classify_cmd_failure(cmd, stderr, stdout)
        if kind in ("no_pr", "already_exists", "already_up_to_date"):
            return proc, kind
        if kind == "conflict":
            raise SubmitError(
                f"branch update hit a merge conflict; resolve locally (rebase/merge) and rerun: {detail}"
            )
        if kind == "permanent":
            raise SubmitError(f"{' '.join(cmd)} failed: {detail}")

        last_err = detail
        if attempt + 1 < max_attempts:
            time.sleep(min(max_delay, base_delay * (2**attempt)))
            continue
        raise SubmitError(f"{' '.join(cmd)} failed after {max_attempts} attempt(s): {last_err}")

    raise SubmitError(f"{' '.join(cmd)} failed after {max_attempts} attempt(s): {last_err}")


def _current_branch(repo_root: Path, base: str) -> str:
    proc = _run_git_once(["rev-parse", "--abbrev-ref", "HEAD"], repo_root)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise SubmitError(f"cannot determine current git branch: {err}")
    branch = proc.stdout.strip()
    if not branch or branch == "HEAD":
        raise SubmitError("cannot submit from detached HEAD; checkout a branch first")
    if branch.startswith("-"):
        raise SubmitError(f"current git branch name must not start with '-': {branch!r}")
    if branch == base:
        raise SubmitError(f"cannot submit directly from base branch {base!r}; create a feature branch first")
    return branch


def _run_check_paper(
    paper_dir: Path,
    *,
    text_file: str | Path | None,
    verify_licence: bool,
    check_runner: Callable[[list[str]], int],
) -> None:
    if not paper_dir.exists() or paper_dir.is_symlink() or not paper_dir.is_dir():
        raise SubmitError(f"paper directory does not exist or is not a regular directory: {paper_dir}")
    argv: list[str] = []
    if text_file is not None:
        argv.append(f"--text={text_file}")
    if verify_licence:
        argv.append("--verify-licence")
    argv.extend(["--", str(paper_dir)])
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = check_runner(argv)
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else 1
    if rc != 0:
        detail = buf.getvalue().strip()
        suffix = f"\n{detail}" if detail else ""
        raise SubmitError(f"a4b check-paper failed with exit code {rc} for {paper_dir}{suffix}")


def _repo_args(repo: str | None) -> list[str]:
    return ["--repo", repo] if repo else []


def _parse_pr_view(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise SubmitError(f"gh pr view returned invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise SubmitError("gh pr view returned unexpected JSON payload")
    return data


def _extract_pr_number(url: str | None) -> int | None:
    if not url:
        return None
    m = PR_URL_NUM_RE.search(url)
    return int(m.group(1)) if m else None


def _needs_branch_update(pr: dict[str, Any]) -> tuple[bool, str | None]:
    merge_state = str(pr.get("mergeStateStatus") or "").strip().upper()
    if merge_state in ("BEHIND", "DIRTY"):
        return True, f"mergeStateStatus={merge_state}"
    comments = pr.get("comments")
    if isinstance(comments, list):
        for item in comments:
            if isinstance(item, dict):
                cbody = item.get("body")
                if isinstance(cbody, str) and _UPDATE_BRANCH_COMMENT_RE.search(cbody):
                    return True, "PR comment requests branch update"
    return False, None


def submit_pr(
    target: str | None = None,
    *,
    paper: str | None = None,
    papers_root: str | Path = "papers",
    agent: str | None = None,
    model: str | None = None,
    base: str = "main",
    title: str | None = None,
    draft: bool = False,
    ready: bool = False,
    skip_check: bool = False,
    text_file: str | Path | None = None,
    verify_licence: bool = False,
    no_update_branch: bool = False,
    dry_run: bool = False,
    repo: str | None = None,
    cwd: str | Path | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    base_delay: float = DEFAULT_BASE_DELAY_S,
    max_delay: float = DEFAULT_MAX_DELAY_S,
    check_runner: Callable[[list[str]], int] | None = None,
) -> dict[str, Any]:
    """Validate a paper entry and idempotently push/create/update its GitHub PR."""
    if draft and ready:
        raise SubmitError("pass at most one of --draft and --ready")
    clean_base = _validate_ref_arg(base, "base")
    clean_repo = validate_repo(repo) if repo is not None else None
    repo_root = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()

    paper_dir, paper_id, resolved_title, resolved_body, _ = _resolve_paper_context(
        target=target,
        paper_flag=paper,
        papers_root=papers_root,
        repo_root=repo_root,
        agent=agent,
        model=model,
        title=title,
    )

    if not skip_check:
        _run_check_paper(
            paper_dir,
            text_file=text_file,
            verify_licence=verify_licence,
            check_runner=check_runner or check_paper.main,
        )

    branch = _current_branch(repo_root, clean_base)

    if dry_run:
        return {
            "status": "dry_run",
            "paper_id": paper_id,
            "paper_dir": str(paper_dir),
            "branch": branch,
            "base": clean_base,
            "title": resolved_title,
            "body": resolved_body,
            "draft": True if draft else (False if ready else None),
            "pr_number": None,
            "pr_url": None,
            "pushed": False,
            "branch_updated": False,
            "checked": not skip_check,
        }

    _run_cmd_with_retry(
        ["git", "push", "-u", "origin", "--", "HEAD"],
        cwd=repo_root,
        max_attempts=max_attempts,
        base_delay=base_delay,
        max_delay=max_delay,
    )

    r_args = _repo_args(clean_repo)
    view_cmd = ["gh", "pr", "view", *r_args, "--json", _PR_VIEW_FIELDS]
    view_proc, view_kind = _run_cmd_with_retry(
        view_cmd,
        cwd=repo_root,
        max_attempts=max_attempts,
        base_delay=base_delay,
        max_delay=max_delay,
    )

    existing_pr: dict[str, Any] | None = None
    if view_kind != "no_pr":
        existing_pr = _parse_pr_view(view_proc)

    if existing_pr is None:
        create_cmd = [
            "gh", "pr", "create", *r_args,
            "--base", clean_base,
            "--title", resolved_title,
            "--body", resolved_body,
        ]
        if draft:
            create_cmd.append("--draft")
        create_proc, create_kind = _run_cmd_with_retry(
            create_cmd,
            cwd=repo_root,
            max_attempts=max_attempts,
            base_delay=base_delay,
            max_delay=max_delay,
        )
        if create_kind == "already_exists":
            view_proc, view_kind = _run_cmd_with_retry(
                view_cmd,
                cwd=repo_root,
                max_attempts=max_attempts,
                base_delay=base_delay,
                max_delay=max_delay,
            )
            if view_kind == "no_pr":
                raise SubmitError("gh pr create reported PR already exists, but gh pr view found none")
            existing_pr = _parse_pr_view(view_proc)
        else:
            pr_url = (create_proc.stdout or "").strip().splitlines()[-1].strip() if (create_proc.stdout or "").strip() else None
            pr_number = _extract_pr_number(pr_url)
            return {
                "status": "created",
                "paper_id": paper_id,
                "paper_dir": str(paper_dir),
                "branch": branch,
                "base": clean_base,
                "title": resolved_title,
                "body": resolved_body,
                "draft": draft,
                "pr_number": pr_number,
                "pr_url": pr_url,
                "pushed": True,
                "branch_updated": False,
                "checked": not skip_check,
            }

    raw_state = existing_pr.get("state")
    state = raw_state.upper() if isinstance(raw_state, str) else ""
    pr_number = existing_pr.get("number")
    pr_url = existing_pr.get("url")
    if state != "OPEN":
        raise SubmitError(f"existing pull request #{pr_number} is {state or 'UNKNOWN'}; cannot update a non-open PR")

    if pr_number is not None:
        if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
            raise SubmitError(f"gh pr view returned invalid pull request number: {pr_number!r}")
        pr_ref = str(pr_number)
    elif pr_url is not None:
        clean_url = _validate_ref_arg(pr_url, "pr_url")
        if not (clean_url.startswith("https://") or clean_url.startswith("http://")):
            raise SubmitError(f"gh pr view returned invalid pull request URL: {clean_url!r}")
        pr_ref = clean_url
    else:
        pr_ref = _validate_ref_arg(branch, "branch")

    edit_body = resolved_body
    preserved_playbook = _extract_playbook_line(existing_pr.get("body"))
    if preserved_playbook is not None:
        edit_body = f"{resolved_body}Playbook: {preserved_playbook}\n"
        if len(edit_body) > MAX_PR_BODY_CHARS:
            raise SubmitError(f"PR body length {len(edit_body)} exceeds {MAX_PR_BODY_CHARS}-char limit")

    _run_cmd_with_retry(
        ["gh", "pr", "edit", *r_args, "--title", resolved_title, "--body", edit_body, "--", pr_ref],
        cwd=repo_root,
        max_attempts=max_attempts,
        base_delay=base_delay,
        max_delay=max_delay,
    )

    is_draft = bool(existing_pr.get("isDraft"))
    if ready and is_draft:
        _run_cmd_with_retry(
            ["gh", "pr", "ready", *r_args, "--", pr_ref],
            cwd=repo_root,
            max_attempts=max_attempts,
            base_delay=base_delay,
            max_delay=max_delay,
        )
        is_draft = False
    elif draft and not is_draft:
        _run_cmd_with_retry(
            ["gh", "pr", "ready", "--undo", *r_args, "--", pr_ref],
            cwd=repo_root,
            max_attempts=max_attempts,
            base_delay=base_delay,
            max_delay=max_delay,
        )
        is_draft = True

    branch_updated = False
    if not no_update_branch:
        needs_update, _ = _needs_branch_update(existing_pr)
        if needs_update:
            _, upd_kind = _run_cmd_with_retry(
                ["gh", "pr", "update-branch", *r_args, "--", pr_ref],
                cwd=repo_root,
                max_attempts=max_attempts,
                base_delay=base_delay,
                max_delay=max_delay,
            )
            branch_updated = upd_kind != "already_up_to_date"

    return {
        "status": "updated",
        "paper_id": paper_id,
        "paper_dir": str(paper_dir),
        "branch": branch,
        "base": clean_base,
        "title": resolved_title,
        "body": edit_body,
        "draft": is_draft,
        "pr_number": pr_number,
        "pr_url": pr_url,
        "pushed": True,
        "branch_updated": branch_updated,
        "checked": not skip_check,
    }
