"""Retry-safe, idempotent pull request submission (`a4b submit`, KAN-223)."""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import hashlib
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
from a4b.data_tables import check_data_entry
from a4b._common import _norm_doi
from a4b.paper_check_v02 import MAX_ENTRY_FILE_BYTES, _AliasUsed, _NoAliasLoader
from a4b.reviews import check_review
from a4b.schema_v02 import qualified_id

PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*$")
PAPER_PATH_RE = re.compile(r"^papers/([^/]+)/(PMC[0-9]{1,12})(?:/.*)?$")
BATCH_PAPER_PATH_RE = re.compile(r"^papers/([^/]+)/(PMC[0-9]{1,12})/(.+)$")
_ENTRY_REL_FILES = frozenset({"paper.yaml", "experiments.yaml", "claims.yaml", "data.yaml"})
_LOGIN_YAML_REL_RE = re.compile(r"^(?:reproductions|reviews|confirmations)/([a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?)\.yaml$")
_REPRO_REL_RE = re.compile(r"^reproductions/([a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?)\.yaml$")
_REVIEW_REL_RE = re.compile(r"^reviews/([a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?)\.yaml$")
_BODY_PAPER_LINE_RE = re.compile(r"(?i)^[\s>*_#-]*(?:[0-9]{1,3}[.)][\s*_]*)?(?:Papers?|Review)[\s*_]*:(.*)$")
_PAPERS_HEADER_RE = re.compile(r"(?i)(?<![A-Za-z])Papers(?![A-Za-z])")
_BODY_BLOCKED_RE = re.compile(r"(?i)^[ \t]*Blocked(?:[ \t]*\([^)]*\))?:(.*)$")
_PMC_TOKEN_RE = re.compile(r"(?i)(?<![0-9A-Za-z])PMC[0-9]{1,12}(?![0-9A-Za-z])")
_ALLOWED_PAPER_SUBDIRS = frozenset({"reproductions", "reviews", "confirmations"})
_STICKY_MARKER = "<!-- a4b-paper-gate -->"
_STICKY_ROW_RE = re.compile(
    r"^\|\s*`?(PMC[0-9]{1,12})`?\s*\|\s*`?([A-Za-z_]+)`?\s*\|\s*`?(pass|fail|not_checked|need_owner|already_merged)`?\s*\|\s*(.*?)\s*\|$",
    re.IGNORECASE,
)
_STICKY_SHA_RE = re.compile(r"(?im)(?:^|[·\s_>])sha:\s*([0-9a-f]{40})(?![0-9a-f])")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)
_GATE_BOT_LOGINS = frozenset({
    "github-actions",
    "github-actions[bot]",
    "a4b-gate-reader",
    "a4b-gate-reader[bot]",
    "a4b-gate-merger",
    "a4b-gate-merger[bot]",
})
_GATE_BOT_IDS = frozenset({41898282})
_ALLOWED_BLOCKED_VALUES = frozenset({
    "",
    "no",
    "none",
    "the step, one heading from docs/join.md, and the reason.",
})
PR_URL_NUM_RE = re.compile(r"/pull/([1-9][0-9]*)\b")
_PR_URL_REPO_RE = re.compile(r"^https?://[^/]+/([^/]+/[^/]+)/pull/[1-9][0-9]*\b")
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

# Matches live gate 25-folder batch cap (KAN-331).
BATCH_MAX_PAPERS = 25
DATA_RECEIPT_CAP_PER_DAY = 5
DATA_RECEIPT_WINDOW_HOURS = 24
MAX_RECEIPTS_SCANNED = 5_000
MAX_DATA_YAML_BYTES = 262_144
MAX_REPRO_YAML_BYTES = 4_096
MAX_REVIEW_YAML_BYTES = 32_768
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


def format_batch_pr_body(
    paper_ids: list[str] | tuple[str, ...],
    agent: str,
    model: str,
    *,
    playbook: str | None = None,
    blocked: dict[str, str] | None = None,
    max_papers: int | None = None,
) -> str:
    """Format PR description for a single-paper or batch PR matching `check_batch_body_rules`."""
    if not paper_ids:
        raise SubmitError("batch PR body requires at least 1 paper ID")
    cap = BATCH_MAX_PAPERS if max_papers is None else max_papers
    if cap < 1:
        raise ValueError(f"max_papers must be >= 1, got {cap}")
    ordered_pids = sorted({validate_paper_id(pid) for pid in paper_ids})
    if len(ordered_pids) > cap:
        raise SubmitError(f"batch PR body exceeds {cap}-paper limit ({len(ordered_pids)})")
    clean_agent = _validate_single_line(agent, "agent")
    clean_model = _validate_single_line(model, "model")
    header_line = f"Paper: {ordered_pids[0]}" if len(ordered_pids) == 1 else f"Papers: {', '.join(ordered_pids)}"
    lines = [header_line, f"Agent: {clean_agent}", f"Model: {clean_model}"]
    if blocked:
        pid_set = set(ordered_pids)
        for pid in sorted(blocked):
            clean_pid = validate_paper_id(pid)
            if clean_pid not in pid_set:
                raise SubmitError(f"blocked paper {clean_pid!r} is not in batch {ordered_pids}")
            clean_reason = _validate_single_line(blocked[pid], f"blocked reason for {clean_pid}")
            lines.append(f"Blocked ({clean_pid}): {clean_reason}")
    else:
        lines.append("Blocked: none")
    if playbook is not None:
        lines.append(f"Playbook: {_validate_single_line(playbook, 'playbook', max_len=500)}")
    body = "\n".join(lines) + "\n"
    if len(body) > MAX_PR_BODY_CHARS:
        raise SubmitError(f"PR body length {len(body)} exceeds {MAX_PR_BODY_CHARS}-char limit")
    return body


def format_batch_pr_title(
    paper_ids: list[str] | tuple[str, ...],
    *,
    title: str | None = None,
    paper_docs: dict[str, dict[str, Any] | None] | None = None,
) -> str:
    """Resolve and validate a single-line PR title for a batch (avoiding mid-PMCID truncation)."""
    if not paper_ids:
        raise SubmitError("batch PR title requires at least 1 paper ID")
    ordered_pids = sorted({validate_paper_id(pid) for pid in paper_ids})
    if len(ordered_pids) == 1:
        doc = paper_docs.get(ordered_pids[0]) if paper_docs else None
        return format_pr_title(ordered_pids[0], title=title, paper_doc=doc)
    if title is not None:
        return _validate_single_line(title, "title", max_len=MAX_TITLE_CHARS)
    full = f"Batch ({len(ordered_pids)} papers): {', '.join(ordered_pids)}"
    if len(full) <= MAX_TITLE_CHARS:
        return full
    prefix = f"Batch ({len(ordered_pids)} papers): "
    shown: list[str] = []
    for pid in ordered_pids:
        candidate = prefix + ", ".join([*shown, pid]) + ", ..."
        if len(candidate) > MAX_TITLE_CHARS:
            break
        shown.append(pid)
    if shown:
        return prefix + ", ".join(shown) + ", ..."
    return f"Batch ({len(ordered_pids)} papers): {ordered_pids[0]}..{ordered_pids[-1]}"[:MAX_TITLE_CHARS]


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


def _extract_blocked_lines(body: Any) -> list[str]:
    """Extract active `Blocked:` / `Blocked (PMCID):` lines that the gate enforces."""
    if not isinstance(body, str):
        return []
    kept: list[str] = []
    seen: set[str] = set()
    for raw_line in body.split("\n"):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        m = _BODY_BLOCKED_RE.match(line)
        if not m:
            continue
        if m.group(1).strip(" \t").lower() in _ALLOWED_BLOCKED_VALUES:
            continue
        normalized = line.strip(" \t")
        if normalized not in seen:
            seen.add(normalized)
            kept.append(normalized)
    return kept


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


def _load_yaml_bounded(path: Path, max_bytes: int, label: str) -> dict[str, Any] | None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SubmitError(f"cannot stat {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise SubmitError(f"{path} must be a regular file, not a symlink or directory")
    if st.st_size > max_bytes:
        raise SubmitError(f"{path} exceeds {max_bytes}-byte size limit")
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


def _read_paper_yaml(paper_dir: Path, *, anchors: tuple[Path, ...] = ()) -> dict[str, Any] | None:
    _check_dir_no_symlinks(paper_dir, anchors)
    return _load_yaml_bounded(paper_dir / "paper.yaml", MAX_ENTRY_FILE_BYTES, "paper.yaml")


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


def _is_allowed_paper_rel(rel: str) -> bool:
    return rel in _ENTRY_REL_FILES or _LOGIN_YAML_REL_RE.fullmatch(rel) is not None


def _parse_porcelain_records(stdout: str) -> list[tuple[str, str, str | None]]:
    tokens = stdout.split("\0")
    records: list[tuple[str, str, str | None]] = []
    idx = 0
    while idx < len(tokens):
        rec = tokens[idx]
        if not rec:
            break
        if len(rec) < 4 or rec[2] != " ":
            raise SubmitError(f"unexpected git status entry: {rec!r}")
        status = rec[:2]
        path = rec[3:]
        prev_path: str | None = None
        if "R" in status or "C" in status:
            prev_path = tokens[idx + 1] if idx + 1 < len(tokens) else None
            idx += 2
        else:
            idx += 1
        records.append((status, path, prev_path))
    return records


def _diff_changed_paths(repo_root: Path, base: str) -> tuple[list[str], str]:
    """Return paths changed between `base` and HEAD plus the resolved diff ref."""
    clean_base = _validate_ref_arg(base, "base")
    candidates = [clean_base] if "/" in clean_base else [f"origin/{clean_base}", clean_base]
    for ref in candidates:
        proc = _run_git_once(["diff", "--name-only", "--no-renames", "-z", f"{ref}...HEAD"], repo_root)
        if proc.returncode == 0:
            paths = [p for p in proc.stdout.split("\0") if p]
            return paths, ref
        err = (proc.stderr or proc.stdout or "").strip()
        low = err.lower()
        if any(tok in low for tok in ("unknown revision", "bad revision", "ambiguous argument", "not a valid object")):
            continue
        raise SubmitError(f"git diff failed: {err}")
    raise SubmitError(f"cannot resolve base ref {clean_base!r} (tried {', '.join(candidates)})")


def _collect_repo_changed_paths(repo_root: Path, base: str) -> tuple[list[str], str]:
    """Return changed paths from `base...HEAD` (no rename hiding) plus working tree status."""
    diff_paths, resolved_ref = _diff_changed_paths(repo_root, base)

    proc = _run_git_once(["status", "--porcelain", "-uall", "-z"], repo_root)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise SubmitError(f"git status failed: {err}")

    status_paths: list[str] = []
    for _, path, prev_path in _parse_porcelain_records(proc.stdout):
        status_paths.append(path)
        if prev_path is not None:
            status_paths.append(prev_path)

    return list(dict.fromkeys([*diff_paths, *status_paths])), resolved_ref


def _collect_batch_paths(
    paths: list[str],
    repo_root: Path,
) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Validate every touched path is inside `papers/<shard>/<PMCID>/` and map pmcid -> folder & rels."""
    folders: dict[str, str] = {}
    rels_by_folder: dict[str, set[str]] = {}
    for path in paths:
        m = BATCH_PAPER_PATH_RE.fullmatch(path)
        if not m:
            raise SubmitError(
                f"changed path {path!r} is outside papers/<shard>/<PMCID>/; batch PRs may only touch paper folders"
            )
        shard, pmcid, rel = m.group(1), m.group(2), m.group(3)
        if shard != pmcid[:7]:
            raise SubmitError(
                f"changed path {path!r} uses shard {shard!r}, expected {pmcid[:7]!r} for {pmcid}"
            )
        if not _is_allowed_paper_rel(rel):
            raise SubmitError(f"disallowed file {path!r} inside papers/{shard}/{pmcid}/")
        folder = f"papers/{shard}/{pmcid}"
        folders[pmcid] = folder
        rels_by_folder.setdefault(folder, set()).add(rel)

    anchors = (repo_root / "papers", repo_root)
    for pmcid in sorted(folders):
        pdir = repo_root / folders[pmcid]
        _check_dir_no_symlinks(pdir, anchors)
        for rel in sorted(rels_by_folder[folders[pmcid]]):
            fpath = pdir / rel
            cur = pdir
            for part in Path(rel).parts:
                cur = cur / part
                try:
                    st = os.lstat(cur)
                except FileNotFoundError:
                    break
                except OSError as exc:
                    raise SubmitError(f"cannot stat {cur}: {exc}") from exc
                if stat.S_ISLNK(st.st_mode):
                    raise SubmitError(f"{fpath} must not use a symbolic link")
    return folders, rels_by_folder


def detect_changed_paper_dirs(
    repo_root: Path,
    *,
    base: str = "origin/main",
    max_papers: int | None = None,
    return_details: bool = False,
) -> list[Path] | tuple[list[Path], dict[str, set[str]], str]:
    """Detect 1..max_papers changed `papers/<shard>/<PMCID>/` folders against `base` + working tree."""
    limit = BATCH_MAX_PAPERS if max_papers is None else max_papers
    if limit < 1:
        raise ValueError(f"max_papers must be >= 1, got {limit}")

    all_paths, resolved_ref = _collect_repo_changed_paths(repo_root, base)
    if not all_paths:
        raise SubmitError(
            "no changed paper directories under papers/<shard>/PMC<id> against base or git status"
        )

    folders, rels_by_folder = _collect_batch_paths(all_paths, repo_root)
    if not folders:
        raise SubmitError(
            "no changed paper directories under papers/<shard>/PMC<id> against base or git status"
        )
    if len(folders) > limit:
        raise SubmitError(
            f"batch has {len(folders)} changed paper directories, above the limit of {limit}"
        )
    ordered = [repo_root / folders[pmcid] for pmcid in sorted(folders)]
    if return_details:
        return ordered, rels_by_folder, resolved_ref
    return ordered


def detect_changed_paper_dir(repo_root: Path) -> Path:
    """Detect a single changed paper folder from `git status --porcelain -uall -z`."""
    proc = _run_git_once(["status", "--porcelain", "-uall", "-z"], repo_root)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise SubmitError(f"git status failed: {err}")

    folders: set[str] = set()
    for _, path, _ in _parse_porcelain_records(proc.stdout):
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


def _push_and_upsert_pr(
    *,
    repo_root: Path,
    clean_base: str,
    clean_repo: str | None,
    branch: str,
    resolved_title: str,
    resolved_body: str,
    draft: bool,
    ready: bool,
    no_update_branch: bool,
    max_attempts: int,
    base_delay: float,
    max_delay: float,
    extra_result: dict[str, Any],
    preserve_blocked: bool = False,
) -> dict[str, Any]:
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
            pr_url = (
                (create_proc.stdout or "").strip().splitlines()[-1].strip()
                if (create_proc.stdout or "").strip()
                else None
            )
            pr_number = _extract_pr_number(pr_url)
            return {
                **extra_result,
                "status": "created",
                "branch": branch,
                "base": clean_base,
                "title": resolved_title,
                "body": resolved_body,
                "draft": draft,
                "pr_number": pr_number,
                "pr_url": pr_url,
                "pushed": True,
                "branch_updated": False,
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
    existing_body = existing_pr.get("body")
    if preserve_blocked:
        preserved_blocked = _extract_blocked_lines(existing_body)
        if preserved_blocked:
            replaced: list[str] = []
            did_replace = False
            edit_lines = (edit_body[:-1] if edit_body.endswith("\n") else edit_body).split("\n")
            for line in edit_lines:
                if line.strip(" \t").lower() == "blocked: none":
                    if not did_replace:
                        replaced.extend(preserved_blocked)
                        did_replace = True
                    continue
                replaced.append(line)
            if not did_replace:
                replaced.extend(preserved_blocked)
            edit_body = "\n".join(replaced) + "\n"
    preserved_playbook = _extract_playbook_line(existing_body)
    if preserved_playbook is not None and "Playbook:" not in edit_body:
        edit_body = f"{edit_body}Playbook: {preserved_playbook}\n"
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
        **extra_result,
        "status": "updated",
        "branch": branch,
        "base": clean_base,
        "title": resolved_title,
        "body": edit_body,
        "draft": is_draft,
        "pr_number": pr_number,
        "pr_url": pr_url,
        "pushed": True,
        "branch_updated": branch_updated,
    }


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

    return _push_and_upsert_pr(
        repo_root=repo_root,
        clean_base=clean_base,
        clean_repo=clean_repo,
        branch=branch,
        resolved_title=resolved_title,
        resolved_body=resolved_body,
        draft=draft,
        ready=ready,
        no_update_branch=no_update_branch,
        max_attempts=max_attempts,
        base_delay=base_delay,
        max_delay=max_delay,
        extra_result={
            "paper_id": paper_id,
            "paper_dir": str(paper_dir),
            "checked": not skip_check,
        },
    )


def _as_nonbool_str(value: Any) -> str | None:
    if value is None or isinstance(value, (bool, dict, list)):
        return None
    s = str(value).strip()
    return s or None


def _ref_exists_on_git(repo_root: Path, ref: str, rel_path: str) -> bool:
    proc = _run_git_once(["cat-file", "-e", f"{ref}:{rel_path}"], repo_root)
    return proc.returncode == 0


def _count_recent_receipts_by_id(repo_root: Path, holder_id: int, *, ref: str = "HEAD") -> int:
    """Count reproductions/*.yaml files added on `ref` within the last 24 hours by `holder_id`."""
    proc = _run_git_once(
        [
            "log",
            ref,
            f"--since={DATA_RECEIPT_WINDOW_HOURS} hours ago",
            "--diff-filter=A",
            "--name-only",
            "--format=@%H",
            "--",
            "papers",
        ],
        repo_root,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().lower()
        if any(tok in err for tok in ("unknown revision", "bad revision", "ambiguous argument", "does not have any commits")):
            return 0
        raise SubmitError(f"git log failed while counting recent reproductions: {proc.stderr or proc.stdout}")
    commit = ""
    receipts: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        if line.startswith("@") and len(line) == 41:
            commit = line[1:]
        elif commit:
            m = BATCH_PAPER_PATH_RE.fullmatch(line)
            if m and _REPRO_REL_RE.fullmatch(m.group(3)):
                receipts.append((commit, line))
    if len(receipts) > MAX_RECEIPTS_SCANNED:
        raise SubmitError(
            f"{len(receipts)} receipts were added in the last {DATA_RECEIPT_WINDOW_HOURS} h; exceeds {MAX_RECEIPTS_SCANNED} limit"
        )
    count = 0
    for rec_commit, rel in receipts:
        show = _run_git_once(["show", f"{rec_commit}:{rel}"], repo_root)
        if show.returncode != 0:
            raise SubmitError(f"git show {rec_commit}:{rel} failed")
        try:
            doc = yaml.load(show.stdout, Loader=_NoAliasLoader)
        except (yaml.YAMLError, _AliasUsed, RecursionError, ValueError):
            continue
        if isinstance(doc, dict):
            prov = doc.get("provenance")
            if isinstance(prov, dict):
                cid = prov.get("contributor_id")
                if not isinstance(cid, bool) and isinstance(cid, int) and cid == holder_id:
                    count += 1
    return count


def check_batch_local(
    paper_dirs: list[Path],
    *,
    repo_root: Path,
    base_ref: str | None = None,
    changed_rels_by_folder: dict[str, set[str]] | None = None,
) -> dict[str, dict[str, Any] | None]:
    """Run local intra-batch uniqueness (pmid, _norm_doi, qualified_id), dependency, and receipt-cap checks."""
    paper_docs: dict[str, dict[str, Any] | None] = {}
    seen_pmids: dict[str, str] = {}
    seen_dois: dict[str, str] = {}
    seen_qids: dict[str, str] = {}
    added_repro_files: list[Path] = []
    repro_contributor_ids: set[int] = set()
    anchors = (repo_root / "papers", repo_root)

    for pdir in paper_dirs:
        rel_folder = pdir.relative_to(repo_root).as_posix()
        m = re.fullmatch(r"papers/([^/]+)/(PMC[0-9]{1,12})", rel_folder)
        if not m or m.group(1) != m.group(2)[:7]:
            raise SubmitError(f"invalid paper folder path {rel_folder!r}; expected papers/<shard>/<PMCID>")
        pmcid = m.group(2)
        if pmcid in paper_docs:
            raise SubmitError(f"duplicate paper directory for {pmcid}")

        paper_doc = _read_paper_yaml(pdir, anchors=anchors)
        if paper_doc is not None:
            y_pid = paper_doc.get("paper_id")
            y_pmc = paper_doc.get("pmcid")
            if y_pid is not None and y_pid != pmcid:
                raise SubmitError(f"{rel_folder}/paper.yaml paper_id ({y_pid!r}) does not match {pmcid!r}")
            if y_pmc is not None and y_pmc != pmcid:
                raise SubmitError(f"{rel_folder}/paper.yaml pmcid ({y_pmc!r}) does not match {pmcid!r}")
            pmid = _as_nonbool_str(paper_doc.get("pmid"))
            if pmid is not None:
                if pmid in seen_pmids:
                    raise SubmitError(f"duplicate pmid {pmid!r} within batch ({seen_pmids[pmid]} and {pmcid})")
                seen_pmids[pmid] = pmcid
            ndoi = _norm_doi(_as_nonbool_str(paper_doc.get("doi")))
            if ndoi is not None:
                if ndoi in seen_dois:
                    raise SubmitError(f"duplicate doi {ndoi!r} within batch ({seen_dois[ndoi]} and {pmcid})")
                seen_dois[ndoi] = pmcid
        paper_docs[pmcid] = paper_doc

        claims_doc = _load_yaml_bounded(pdir / "claims.yaml", MAX_ENTRY_FILE_BYTES, "claims.yaml")
        if claims_doc is not None:
            c_pid = claims_doc.get("paper_id")
            if c_pid is not None and c_pid != pmcid:
                raise SubmitError(f"{rel_folder}/claims.yaml paper_id ({c_pid!r}) does not match {pmcid!r}")
            raw_claims = claims_doc.get("claims")
            if isinstance(raw_claims, list):
                for claim in raw_claims:
                    if not isinstance(claim, dict):
                        continue
                    raw_cid = claim.get("claim_id") if claim.get("claim_id") is not None else claim.get("id")
                    if isinstance(raw_cid, str) and raw_cid.strip():
                        cid = raw_cid.strip()
                        if "." in cid:
                            prefix = cid.split(".", 1)[0]
                            if PMCID_RE.fullmatch(prefix.upper()) and prefix.upper() != pmcid:
                                raise SubmitError(
                                    f"claim_id {cid!r} in {pmcid} uses another paper's prefix"
                                )
                        qid = qualified_id(pmcid, cid)
                        if qid in seen_qids:
                            raise SubmitError(
                                f"duplicate qualified_id {qid!r} within batch ({seen_qids[qid]} and {pmcid})"
                            )
                        seen_qids[qid] = pmcid

        rels = changed_rels_by_folder.get(rel_folder) if changed_rels_by_folder else None
        is_new_paper = base_ref is not None and not _ref_exists_on_git(repo_root, base_ref, f"{rel_folder}/paper.yaml")
        repro_dir = pdir / "reproductions"
        review_dir = pdir / "reviews"
        if is_new_paper:
            has_repro = repro_dir.is_dir() and any(repro_dir.iterdir())
            has_review = review_dir.is_dir() and any(review_dir.iterdir())
            if has_repro or has_review:
                raise SubmitError(
                    f"{pmcid}: cannot add a new paper and reproductions/ or reviews/ in the same PR"
                )

        if rels is not None:
            folder_repros = [pdir / r for r in sorted(rels) if _REPRO_REL_RE.fullmatch(r)]
        elif repro_dir.is_dir():
            folder_repros = sorted(pdir.glob("reproductions/*.yaml"))
        else:
            folder_repros = []
        for rpath in folder_repros:
            if base_ref is not None:
                rel_in_repo = rpath.relative_to(repo_root).as_posix()
                if _ref_exists_on_git(repo_root, base_ref, rel_in_repo):
                    continue
            rdoc = _load_yaml_bounded(rpath, MAX_REPRO_YAML_BYTES, rpath.name)
            if rdoc is None:
                continue
            prov = rdoc.get("provenance")
            uid = prov.get("contributor_id") if isinstance(prov, dict) else None
            if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
                raise SubmitError(f"{rpath}: provenance.contributor_id must be a positive integer")
            repro_contributor_ids.add(uid)
            added_repro_files.append(rpath)

    if added_repro_files:
        if len(repro_contributor_ids) != 1:
            raise SubmitError("all added reproductions in a batch must belong to one provenance.contributor_id")
        holder_id = next(iter(repro_contributor_ids))
        merged_24h = _count_recent_receipts_by_id(repo_root, holder_id, ref=base_ref or "HEAD")
        if merged_24h + len(added_repro_files) > DATA_RECEIPT_CAP_PER_DAY:
            raise SubmitError(
                f"reproduction cap reached: {merged_24h} merged in last {DATA_RECEIPT_WINDOW_HOURS} h + "
                f"{len(added_repro_files)} in batch exceeds daily limit of {DATA_RECEIPT_CAP_PER_DAY} "
                f"for contributor_id {holder_id}"
            )
    return paper_docs


def _strip_html_comments_linear(text: str) -> str:
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        start = text.find("<!--", pos)
        if start < 0:
            out.append(text[pos:])
            break
        out.append(text[pos:start])
        end = text.find("-->", start + 4)
        if end < 0:
            break
        out.append(" ")
        pos = end + 3
    return "".join(out)


def _strip_md_bold_backticks(text: str) -> str:
    return text.replace("**", "").replace("__", "").replace("`", "")


def _parse_papers_continuation_line(line: str) -> list[str] | None:
    if not line or line[0] not in (" ", "\t"):
        return None
    stripped = line.strip(" \t")
    if not stripped or stripped[0] in ("#", "<", ">"):
        return None
    if stripped.startswith(("- ", "* ", "+ ")):
        stripped = stripped[2:].lstrip(" \t")
    if not stripped or ":" in stripped or "#" in stripped or "<" in stripped or ">" in stripped:
        return None
    cleaned = _strip_md_bold_backticks(stripped)
    tokens = [tok.strip("*_") for tok in re.split(r"[\s,]+", cleaned) if tok.strip("*_")]
    if not tokens or not all(PMCID_RE.fullmatch(tok.upper()) for tok in tokens):
        return None
    return [tok.upper() for tok in tokens]


def _extract_pr_pmcids(pr: dict[str, Any]) -> set[str]:
    found: set[str] = set()
    files = pr.get("files")
    if isinstance(files, list):
        for item in files:
            if not isinstance(item, dict):
                continue
            fname = item.get("path") or item.get("filename")
            if isinstance(fname, str):
                m = PAPER_PATH_RE.match(fname)
                if m:
                    found.add(m.group(2).upper())
    body = pr.get("body")
    if isinstance(body, str):
        in_papers_continuation = False
        for line in _strip_html_comments_linear(body).splitlines():
            m = _BODY_PAPER_LINE_RE.match(line)
            if m:
                header_prefix = line[: m.start(1)]
                is_papers_plural = bool(_PAPERS_HEADER_RE.search(header_prefix))
                found.update(
                    tok.upper() for tok in _PMC_TOKEN_RE.findall(_strip_md_bold_backticks(m.group(1)))
                )
                in_papers_continuation = is_papers_plural
                continue
            if in_papers_continuation:
                if _BODY_BLOCKED_RE.match(line):
                    in_papers_continuation = False
                    continue
                cont_ids = _parse_papers_continuation_line(line)
                if cont_ids is not None:
                    found.update(cont_ids)
                else:
                    in_papers_continuation = False
    title = pr.get("title")
    if isinstance(title, str):
        found.update(tok.upper() for tok in _PMC_TOKEN_RE.findall(title))
    return found


def _is_same_repo_pr(pr: dict[str, Any], target_repo: str | None) -> bool:
    is_cross = pr.get("isCrossRepository")
    if is_cross is True:
        return False
    owner_obj = pr.get("headRepositoryOwner")
    owner_login = owner_obj.get("login") if isinstance(owner_obj, dict) else None
    repo_obj = pr.get("headRepository")
    repo_name = repo_obj.get("name") if isinstance(repo_obj, dict) else None
    if target_repo is not None:
        target_owner, target_name = target_repo.lower().split("/", 1)
        if isinstance(owner_login, str) and owner_login.strip():
            if owner_login.strip().lower() != target_owner:
                return False
            if isinstance(repo_name, str) and repo_name.strip():
                return repo_name.strip().lower() == target_name
            return True
    return is_cross is False


def check_open_pr_duplicates(
    paper_ids: list[str] | tuple[str, ...],
    *,
    repo: str | None = None,
    cwd: Path | None = None,
    current_branch: str | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    base_delay: float = DEFAULT_BASE_DELAY_S,
    max_delay: float = DEFAULT_MAX_DELAY_S,
) -> dict[str, Any]:
    """Advisory `gh pr list` duplicate check against open PRs before pushing."""
    clean_repo = validate_repo(repo) if repo is not None else None
    repo_root = cwd or Path.cwd()
    target_set = {validate_paper_id(pid) for pid in paper_ids}
    cmd = [
        "gh",
        "pr",
        "list",
        *_repo_args(clean_repo),
        "--state",
        "open",
        "--limit",
        "200",
        "--json",
        "number,title,body,files,headRefName,isCrossRepository,headRepositoryOwner,headRepository",
    ]
    overlaps: list[dict[str, Any]] = []
    warnings: list[str] = []
    try:
        proc, _ = _run_cmd_with_retry(
            cmd,
            cwd=repo_root,
            max_attempts=max_attempts,
            base_delay=base_delay,
            max_delay=max_delay,
        )
    except SubmitError as exc:
        msg = f"advisory open-PR duplicate check skipped: {exc}"
        warnings.append(msg)
        return {"overlaps": overlaps, "warnings": warnings}
    try:
        prs = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        warnings.append(f"advisory open-PR duplicate check skipped: invalid JSON ({exc})")
        return {"overlaps": overlaps, "warnings": warnings}
    if not isinstance(prs, list):
        warnings.append("advisory open-PR duplicate check skipped: unexpected JSON payload")
        return {"overlaps": overlaps, "warnings": warnings}

    for pr in prs:
        if not isinstance(pr, dict):
            continue
        head_ref = pr.get("headRefName")
        if isinstance(head_ref, str):
            if current_branch and head_ref == current_branch:
                continue
            if head_ref.startswith("bot/batch-merge-") and _is_same_repo_pr(pr, clean_repo):
                continue
        pr_pmcids = _extract_pr_pmcids(pr) & target_set
        if not pr_pmcids:
            continue
        pr_num = pr.get("number")
        pr_title = pr.get("title") or ""
        for pid in sorted(pr_pmcids):
            overlaps.append({"pmcid": pid, "pr_number": pr_num, "title": pr_title})
            warnings.append(f"{pid} already appears in open PR #{pr_num} ({pr_title})")
    return {"overlaps": overlaps, "warnings": warnings}


def _resolve_batch_agent_model(
    paper_dirs: list[Path],
    paper_docs: dict[str, dict[str, Any] | None],
    *,
    changed_rels_by_folder: dict[str, set[str]] | None,
    agent: str | None,
    model: str | None,
) -> tuple[str, str]:
    agents: set[str] = set()
    models: set[str] = set()
    if agent is None or model is None:
        for pdir in paper_dirs:
            pmcid = pdir.name
            rel_folder = f"papers/{pmcid[:7]}/{pmcid}"
            rels = changed_rels_by_folder.get(rel_folder) if changed_rels_by_folder else None
            if rels and not (rels & {"paper.yaml", "experiments.yaml", "claims.yaml", "data.yaml"}):
                for rel in sorted(rels):
                    if _REPRO_REL_RE.fullmatch(rel):
                        rdoc = _load_yaml_bounded(pdir / rel, MAX_REPRO_YAML_BYTES, rel)
                        prov = rdoc.get("provenance") if isinstance(rdoc, dict) else None
                        if isinstance(prov, dict):
                            if isinstance(prov.get("agent"), str) and prov["agent"].strip():
                                agents.add(prov["agent"].strip())
                            if isinstance(prov.get("model"), str) and prov["model"].strip():
                                models.add(prov["model"].strip())
                    elif _REVIEW_REL_RE.fullmatch(rel):
                        rvdoc = _load_yaml_bounded(pdir / rel, MAX_REVIEW_YAML_BYTES, rel)
                        prov = rvdoc.get("provenance") if isinstance(rvdoc, dict) else None
                        if isinstance(prov, dict) and isinstance(prov.get("model"), str) and prov["model"].strip():
                            models.add(prov["model"].strip())
                continue
            pdoc = paper_docs.get(pmcid)
            prov = pdoc.get("provenance") if isinstance(pdoc, dict) else None
            if prov is not None and not isinstance(prov, dict):
                raise SubmitError(f"{rel_folder}/paper.yaml provenance must be a mapping")
            if isinstance(prov, dict):
                if isinstance(prov.get("agent"), str) and prov["agent"].strip():
                    agents.add(prov["agent"].strip())
                if isinstance(prov.get("model"), str) and prov["model"].strip():
                    models.add(prov["model"].strip())

    if agent is not None:
        clean_agent = _validate_single_line(agent, "agent")
    elif len(agents) == 1:
        clean_agent = _validate_single_line(next(iter(agents)), "agent")
    elif not agents:
        raise SubmitError("agent is required (set provenance.agent or pass --agent)")
    else:
        raise SubmitError(f"papers in batch have multiple provenance.agent values {sorted(agents)}; pass --agent")

    if model is not None:
        clean_model = _validate_single_line(model, "model")
    elif len(models) == 1:
        clean_model = _validate_single_line(next(iter(models)), "model")
    elif not models:
        raise SubmitError("model is required (set provenance.model or pass --model)")
    else:
        raise SubmitError(f"papers in batch have multiple provenance.model values {sorted(models)}; pass --model")

    return clean_agent, clean_model


def _run_batch_folder_checks(
    paper_dirs: list[Path],
    *,
    repo_root: Path,
    changed_rels_by_folder: dict[str, set[str]] | None,
    text_file: str | Path | None,
    verify_licence: bool,
    check_runner: Callable[[list[str]], int] | None,
    data_check_runner: Callable[..., dict[str, Any]] | None,
    review_check_runner: Callable[[Path, Path], list[str]] | None,
) -> None:
    if text_file is not None and len(paper_dirs) > 1:
        raise SubmitError("--text cannot be used for a multi-paper batch (>1 folder)")
    paper_fn = check_runner or check_paper.main
    data_fn = data_check_runner or check_data_entry
    review_fn = review_check_runner or check_review

    for pdir in paper_dirs:
        rel_folder = pdir.relative_to(repo_root).as_posix()
        rels = changed_rels_by_folder.get(rel_folder) if changed_rels_by_folder else None
        run_paper = rels is None or bool(rels & {"paper.yaml", "experiments.yaml", "claims.yaml"})
        run_data = (pdir / "data.yaml").is_file() and (
            rels is None
            or "data.yaml" in rels
            or any(_REPRO_REL_RE.fullmatch(r) for r in rels)
        )
        review_rels = sorted(r for r in (rels or ()) if _REVIEW_REL_RE.fullmatch(r))
        if rels is None and not (pdir / "paper.yaml").is_file():
            run_paper = False

        if run_paper:
            _run_check_paper(
                pdir,
                text_file=text_file,
                verify_licence=verify_licence,
                check_runner=paper_fn,
            )
        if run_data:
            dres = data_fn(pdir, repo_root=repo_root, verify_sources=verify_licence)
            if dres.get("not_checked") or not dres.get("passed"):
                detail = "; ".join(str(e) for e in (dres.get("errors") or [])) or str(dres.get("reason") or "failed")
                raise SubmitError(f"a4b check-data failed for {pdir}: {detail}")
        for r_rel in review_rels:
            probs = review_fn(pdir, pdir / r_rel)
            if probs:
                raise SubmitError(f"a4b check-review failed for {pdir / r_rel}: {'; '.join(probs)}")


def _enumerate_paper_dir_rels(pdir: Path) -> set[str]:
    """Enumerate regular files inside `pdir`, rejecting symlinks and disallowed files or subdirectories."""
    rels: set[str] = set()

    def _walk(cur: Path, depth: int) -> None:
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError as exc:
            raise SubmitError(f"cannot scan {cur}: {exc}") from exc
        for entry in entries:
            epath = Path(entry.path)
            try:
                st = os.lstat(epath)
            except OSError as exc:
                raise SubmitError(f"cannot stat {epath}: {exc}") from exc
            if stat.S_ISLNK(st.st_mode):
                raise SubmitError(f"{epath} must not use a symbolic link")
            rel = epath.relative_to(pdir).as_posix()
            if stat.S_ISDIR(st.st_mode):
                if depth != 0 or entry.name not in _ALLOWED_PAPER_SUBDIRS:
                    raise SubmitError(f"disallowed directory {rel!r} inside {pdir}")
                _walk(epath, depth + 1)
                continue
            if not stat.S_ISREG(st.st_mode):
                raise SubmitError(f"{epath} must be a regular file")
            if not _is_allowed_paper_rel(rel):
                raise SubmitError(f"disallowed file {rel!r} inside {pdir}")
            rels.add(rel)

    _walk(pdir, 0)
    if not rels:
        raise SubmitError(f"paper directory {pdir} contains no entry files")
    return rels


def _resolve_explicit_batch_dirs(
    targets: list[str],
    *,
    papers_root: str | Path,
    repo_root: Path,
    base: str = "main",
    max_papers: int | None = None,
) -> tuple[list[Path], dict[str, set[str]], str]:
    limit = BATCH_MAX_PAPERS if max_papers is None else max_papers
    if limit < 1:
        raise ValueError(f"max_papers must be >= 1, got {limit}")
    base_root = Path(papers_root)
    if not base_root.is_absolute():
        base_root = repo_root / base_root
    if len(targets) > limit:
        raise SubmitError(f"batch has {len(targets)} targets, above the limit of {limit}")
    seen: dict[str, Path] = {}
    anchors = (base_root, repo_root)
    for raw in targets:
        cleaned = _validate_single_line(raw, "paper")
        if PMCID_RE.fullmatch(cleaned):
            pdir = base_root / cleaned[:7] / cleaned
        else:
            p = Path(cleaned)
            pdir = p if p.is_absolute() else (repo_root / p)
        try:
            rel = pdir.relative_to(repo_root).as_posix()
        except ValueError as exc:
            raise SubmitError(f"target {raw!r} is outside repository root {repo_root}") from exc
        m = re.fullmatch(r"papers/([^/]+)/(PMC[0-9]{1,12})", rel)
        if not m or m.group(1) != m.group(2)[:7]:
            raise SubmitError(f"target {raw!r} must resolve to papers/<shard>/<PMCID>/")
        pmcid = m.group(2)
        _check_dir_no_symlinks(pdir, anchors)
        if not pdir.is_dir():
            raise SubmitError(f"paper directory does not exist: {pdir}")
        seen[pmcid] = pdir

    ordered = [seen[pmcid] for pmcid in sorted(seen)]
    disk_rels_by_folder = {
        pdir.relative_to(repo_root).as_posix(): _enumerate_paper_dir_rels(pdir)
        for pdir in ordered
    }
    all_paths, resolved_ref = _collect_repo_changed_paths(repo_root, base)
    git_rels_by_folder: dict[str, set[str]] = {}
    if all_paths:
        _, git_rels_by_folder = _collect_batch_paths(all_paths, repo_root)
        extra_folders = sorted(set(git_rels_by_folder) - set(disk_rels_by_folder))
        if extra_folders:
            raise SubmitError(
                f"changed paper directories outside explicit targets ({', '.join(extra_folders)}); "
                "include all changed folders or clean extra changes before submitting"
            )
    unchanged = sorted(folder for folder in disk_rels_by_folder if not git_rels_by_folder.get(folder))
    if unchanged:
        raise SubmitError(
            f"explicit target folder(s) have no changes against {resolved_ref} or working tree: "
            f"{', '.join(unchanged)}"
        )
    changed_rels_by_folder = {
        folder: git_rels_by_folder[folder]
        for folder in disk_rels_by_folder
    }
    return ordered, changed_rels_by_folder, resolved_ref


def submit_batch(
    targets: list[str] | None = None,
    *,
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
    max_papers: int | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    base_delay: float = DEFAULT_BASE_DELAY_S,
    max_delay: float = DEFAULT_MAX_DELAY_S,
    check_runner: Callable[[list[str]], int] | None = None,
    data_check_runner: Callable[..., dict[str, Any]] | None = None,
    review_check_runner: Callable[[Path, Path], list[str]] | None = None,
) -> dict[str, Any]:
    """Validate 1..max_papers paper folders, check uniqueness/open PRs, commit only those folders, and upsert PR."""
    if draft and ready:
        raise SubmitError("pass at most one of --draft and --ready")
    clean_base = _validate_ref_arg(base, "base")
    clean_repo = validate_repo(repo) if repo is not None else None
    repo_root = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
    limit = BATCH_MAX_PAPERS if max_papers is None else max_papers
    if limit < 1:
        raise ValueError(f"max_papers must be >= 1, got {limit}")

    if targets:
        paper_dirs, changed_rels_by_folder, diff_ref = _resolve_explicit_batch_dirs(
            targets,
            papers_root=papers_root,
            repo_root=repo_root,
            base=clean_base,
            max_papers=limit,
        )
    else:
        paper_dirs, changed_rels_by_folder, diff_ref = detect_changed_paper_dirs(
            repo_root,
            base=clean_base,
            max_papers=limit,
            return_details=True,
        )

    paper_docs = check_batch_local(
        paper_dirs,
        repo_root=repo_root,
        base_ref=diff_ref,
        changed_rels_by_folder=changed_rels_by_folder,
    )
    paper_ids = [pdir.name for pdir in paper_dirs]
    clean_agent, clean_model = _resolve_batch_agent_model(
        paper_dirs,
        paper_docs,
        changed_rels_by_folder=changed_rels_by_folder,
        agent=agent,
        model=model,
    )

    if not skip_check:
        _run_batch_folder_checks(
            paper_dirs,
            repo_root=repo_root,
            changed_rels_by_folder=changed_rels_by_folder,
            text_file=text_file,
            verify_licence=verify_licence,
            check_runner=check_runner,
            data_check_runner=data_check_runner,
            review_check_runner=review_check_runner,
        )

    resolved_title = format_batch_pr_title(paper_ids, title=title, paper_docs=paper_docs)
    resolved_body = format_batch_pr_body(paper_ids, clean_agent, clean_model, max_papers=limit)

    rev_proc = _run_git_once(["rev-parse", "--abbrev-ref", "HEAD"], repo_root)
    if rev_proc.returncode != 0:
        err = (rev_proc.stderr or rev_proc.stdout or "").strip()
        raise SubmitError(f"cannot determine current git branch: {err}")
    current_branch = rev_proc.stdout.strip()
    if not current_branch or current_branch == "HEAD":
        raise SubmitError("cannot submit from detached HEAD; checkout a branch first")
    if current_branch.startswith("-"):
        raise SubmitError(f"current git branch name must not start with '-': {current_branch!r}")

    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    batch_hash = hashlib.sha256(",".join(paper_ids).encode("utf-8")).hexdigest()[:8]
    target_branch = f"batch/{date_str}-{batch_hash}" if current_branch == clean_base else current_branch

    if dry_run:
        return {
            "status": "dry_run",
            "mode": "batch",
            "batch_size": len(paper_ids),
            "paper_ids": paper_ids,
            "paper_dirs": [str(p) for p in paper_dirs],
            "branch": target_branch,
            "base": clean_base,
            "title": resolved_title,
            "body": resolved_body,
            "draft": True if draft else (False if ready else None),
            "pr_number": None,
            "pr_url": None,
            "pushed": False,
            "branch_updated": False,
            "checked": not skip_check,
            "open_pr_overlaps": [],
            "warnings": [],
        }

    open_check = check_open_pr_duplicates(
        paper_ids,
        repo=clean_repo,
        cwd=repo_root,
        current_branch=target_branch,
        max_attempts=max_attempts,
        base_delay=base_delay,
        max_delay=max_delay,
    )
    for warn in open_check["warnings"]:
        import sys
        print(f"warning: {warn}", file=sys.stderr)

    # Ensure nothing outside the batch paper folders is staged before committing.
    allowed_prefixes = tuple(f"{p.relative_to(repo_root).as_posix()}/" for p in paper_dirs)
    staged_proc = _run_git_once(["diff", "--cached", "--name-only", "--no-renames", "-z"], repo_root)
    if staged_proc.returncode != 0:
        raise SubmitError(f"git diff --cached failed: {(staged_proc.stderr or '').strip()}")
    for spath in [s for s in staged_proc.stdout.split("\0") if s]:
        if not spath.startswith(allowed_prefixes):
            raise SubmitError(f"staged file {spath!r} is outside batch paper directories")

    if current_branch == clean_base:
        exists_proc = _run_git_once(["show-ref", "--verify", "--quiet", f"refs/heads/{target_branch}"], repo_root)
        if exists_proc.returncode == 0:
            raise SubmitError(
                f"batch branch {target_branch!r} already exists; check it out or remove it before submitting"
            )
        co_proc = _run_git_once(["checkout", "-b", target_branch], repo_root)
        if co_proc.returncode != 0:
            raise SubmitError(f"git checkout -b {target_branch} failed: {(co_proc.stderr or co_proc.stdout).strip()}")

    rel_folders = [p.relative_to(repo_root).as_posix() for p in paper_dirs]
    add_proc = _run_git_once(["add", "--", *rel_folders], repo_root)
    if add_proc.returncode != 0:
        raise SubmitError(f"git add failed: {(add_proc.stderr or add_proc.stdout).strip()}")

    has_staged = _run_git_once(["diff", "--cached", "--quiet"], repo_root)
    if has_staged.returncode not in (0, 1):
        raise SubmitError(f"git diff --cached --quiet failed: {(has_staged.stderr or '').strip()}")
    if has_staged.returncode == 1:
        commit_msg = (
            f"Add {paper_ids[0]} entry"
            if len(paper_ids) == 1
            else f"Add batch of {len(paper_ids)} papers ({paper_ids[0]}..{paper_ids[-1]})"
        )
        c_proc = _run_git_once(["commit", "-m", commit_msg, "--", *rel_folders], repo_root)
        if c_proc.returncode != 0:
            raise SubmitError(f"git commit failed: {(c_proc.stderr or c_proc.stdout).strip()}")

    return _push_and_upsert_pr(
        repo_root=repo_root,
        clean_base=clean_base,
        clean_repo=clean_repo,
        branch=target_branch,
        resolved_title=resolved_title,
        resolved_body=resolved_body,
        draft=draft,
        ready=ready,
        no_update_branch=no_update_branch,
        max_attempts=max_attempts,
        base_delay=base_delay,
        max_delay=max_delay,
        extra_result={
            "mode": "batch",
            "batch_size": len(paper_ids),
            "paper_ids": paper_ids,
            "paper_dirs": [str(p) for p in paper_dirs],
            "checked": not skip_check,
            "open_pr_overlaps": open_check["overlaps"],
            "warnings": open_check["warnings"],
        },
        preserve_blocked=True,
    )


def _is_trusted_gate_comment(item: dict[str, Any]) -> bool:
    author = item.get("author")
    if not isinstance(author, dict):
        author = item.get("user")
    if not isinstance(author, dict):
        return False
    login = author.get("login")
    if isinstance(login, str) and login.strip():
        return login.strip().lower() in _GATE_BOT_LOGINS
    uid = author.get("databaseId") if author.get("databaseId") is not None else author.get("id")
    return not isinstance(uid, bool) and isinstance(uid, int) and uid in _GATE_BOT_IDS


def _parse_sticky_batch_comment(comments: Any) -> tuple[dict[str, str], str | None]:
    """Parse per-paper verdicts and footer SHA from the latest trusted `<!-- a4b-paper-gate -->` comment."""
    if not isinstance(comments, list):
        return {}, None
    sticky_bodies: list[str] = []
    for item in comments:
        if isinstance(item, dict) and _is_trusted_gate_comment(item):
            body = item.get("body")
            if isinstance(body, str) and _STICKY_MARKER in body:
                sticky_bodies.append(body)
    if not sticky_bodies:
        return {}, None

    latest = sticky_bodies[-1]
    verdicts: dict[str, str] = {}
    for line in latest.splitlines():
        m = _STICKY_ROW_RE.match(line.strip())
        if not m:
            continue
        pmcid = m.group(1).upper()
        verdict = m.group(3).lower()
        notes = m.group(4).strip().lower()
        if verdict == "pass":
            if "dropped at merge re-verify" in notes:
                verdict = "fail"
            elif re.match(r"^merged\b", notes) or "already merged" in notes:
                verdict = "already_merged"
        verdicts[pmcid] = verdict
    sha_matches = _STICKY_SHA_RE.findall(latest)
    checked_sha = sha_matches[-1].lower() if sha_matches else None
    return verdicts, checked_sha


def _parse_sticky_batch_verdicts(comments: Any) -> dict[str, str]:
    """Parse per-paper verdicts from the latest trusted `<!-- a4b-paper-gate -->` sticky comment table."""
    return _parse_sticky_batch_comment(comments)[0]


def _parse_paginated_json_list(raw: str) -> list[Any]:
    decoder = json.JSONDecoder()
    idx = 0
    n = len(raw)
    items: list[Any] = []
    while idx < n:
        while idx < n and raw[idx].isspace():
            idx += 1
        if idx >= n:
            break
        try:
            obj, idx = decoder.raw_decode(raw, idx)
        except json.JSONDecodeError as exc:
            raise SubmitError(f"gh api returned invalid JSON: {exc}") from exc
        if not isinstance(obj, list):
            raise SubmitError("gh api returned unexpected JSON payload")
        for elem in obj:
            if isinstance(elem, list):
                items.extend(elem)
            else:
                items.append(elem)
    return items


def _resolve_pr_api_repo(pr_url: Any, clean_repo: str | None) -> str:
    if clean_repo is not None:
        return clean_repo
    if isinstance(pr_url, str):
        m = _PR_URL_REPO_RE.match(pr_url.strip())
        if m:
            return validate_repo(m.group(1))
    return ":owner/:repo"


def _parse_pr_paper_path(path: Any, pr_number: int) -> tuple[str, str]:
    if not isinstance(path, str):
        raise SubmitError(f"PR #{pr_number} returned non-string file path: {path!r}")
    m = BATCH_PAPER_PATH_RE.fullmatch(path)
    if not m or m.group(1) != m.group(2)[:7] or ".." in Path(m.group(3)).parts:
        raise SubmitError(f"PR #{pr_number} touches unsupported path {path!r}")
    return m.group(2), f"papers/{m.group(1)}/{m.group(2)}"


def _extract_body_header_value(body: Any, key: str) -> str | None:
    if not isinstance(body, str):
        return None
    m = re.search(rf"(?im)^[ \t]*{re.escape(key)}:[ \t]*([^\r\n]+)$", body)
    if not m:
        return None
    val = m.group(1).strip()
    if not val or _has_forbidden_chars(val, allow_newlines=False):
        return None
    return val


def split_failing_pr(
    pr_number: int,
    *,
    agent: str | None = None,
    model: str | None = None,
    base: str | None = None,
    title: str | None = None,
    draft: bool = False,
    ready: bool = False,
    no_update_branch: bool = False,
    dry_run: bool = False,
    repo: str | None = None,
    cwd: str | Path | None = None,
    max_papers: int | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    base_delay: float = DEFAULT_BASE_DELAY_S,
    max_delay: float = DEFAULT_MAX_DELAY_S,
) -> dict[str, Any]:
    """Create a clean split branch and PR containing only the passing files from batch PR `#pr_number`."""
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        raise SubmitError(f"PR number must be a positive integer, got {pr_number!r}")
    if draft and ready:
        raise SubmitError("pass at most one of --draft and --ready")
    clean_repo = validate_repo(repo) if repo is not None else None
    repo_root = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()

    # Refuse before touching branches if uncommitted local work exists.
    status_proc = _run_git_once(["status", "--porcelain", "-uall", "-z"], repo_root)
    if status_proc.returncode != 0:
        raise SubmitError(f"git status failed: {(status_proc.stderr or status_proc.stdout).strip()}")
    if status_proc.stdout.strip("\0"):
        raise SubmitError(
            "working tree has uncommitted changes; commit or stash local work before running --split-failing"
        )

    r_args = _repo_args(clean_repo)
    view_proc, view_kind = _run_cmd_with_retry(
        [
            "gh",
            "pr",
            "view",
            *r_args,
            "--json",
            "number,url,state,title,body,headRefName,baseRefName,headRefOid,comments",
            "--",
            str(pr_number),
        ],
        cwd=repo_root,
        max_attempts=max_attempts,
        base_delay=base_delay,
        max_delay=max_delay,
    )
    if view_kind == "no_pr":
        raise SubmitError(f"pull request #{pr_number} not found")
    pr_data = _parse_pr_view(view_proc)
    state = str(pr_data.get("state") or "").upper()
    if state != "OPEN":
        raise SubmitError(f"pull request #{pr_number} is {state or 'UNKNOWN'}; expected OPEN")

    clean_base = _validate_ref_arg(base or pr_data.get("baseRefName") or "main", "base")

    verdicts, checked_sha = _parse_sticky_batch_comment(pr_data.get("comments"))
    if not verdicts:
        raise SubmitError(
            f"PR #{pr_number} has no trusted {_STICKY_MARKER} batch verdict table to split passing vs failing papers"
        )
    if not checked_sha:
        raise SubmitError(f"PR #{pr_number} gate verdict comment is missing checked commit sha")
    raw_head_oid = pr_data.get("headRefOid")
    if not isinstance(raw_head_oid, str) or not _SHA_RE.fullmatch(raw_head_oid.strip()):
        raise SubmitError(f"PR #{pr_number} did not report a valid headRefOid")
    head_oid = raw_head_oid.strip().lower()
    if head_oid != checked_sha:
        raise SubmitError(
            f"PR #{pr_number} head commit {head_oid[:12]} does not match gate-checked commit {checked_sha[:12]}; "
            "wait for the gate to re-run before splitting"
        )

    api_repo = _resolve_pr_api_repo(pr_data.get("url"), clean_repo)
    files_proc, _ = _run_cmd_with_retry(
        ["gh", "api", "--paginate", f"repos/{api_repo}/pulls/{pr_number}/files"],
        cwd=repo_root,
        max_attempts=max_attempts,
        base_delay=base_delay,
        max_delay=max_delay,
    )
    pr_files = _parse_paginated_json_list(files_proc.stdout)

    folders_by_pmcid: dict[str, str] = {}
    files_by_pmcid: dict[str, list[tuple[str, str, str | None]]] = {}
    cross_paper_renames: list[tuple[str, str]] = []
    for item in pr_files:
        if not isinstance(item, dict):
            continue
        fname = item.get("filename") or item.get("path")
        pmcid, folder = _parse_pr_paper_path(fname, pr_number)
        status = str(item.get("status") or "").strip().lower()
        prev_raw = item.get("previous_filename")
        prev_fname: str | None = None
        if prev_raw is not None:
            prev_pmcid, _ = _parse_pr_paper_path(prev_raw, pr_number)
            prev_fname = str(prev_raw)
            if prev_pmcid != pmcid:
                cross_paper_renames.append((prev_pmcid, pmcid))
        folders_by_pmcid[pmcid] = folder
        files_by_pmcid.setdefault(pmcid, []).append((status, str(fname), prev_fname))
    if not folders_by_pmcid:
        raise SubmitError(f"PR #{pr_number} has no changed paper folders")

    passing_pmcids = sorted(pmcid for pmcid in folders_by_pmcid if verdicts.get(pmcid) == "pass")
    failing_pmcids = sorted(
        pmcid for pmcid in folders_by_pmcid if verdicts.get(pmcid) not in ("pass", "already_merged")
    )
    already_merged_pmcids = sorted(
        pmcid for pmcid in folders_by_pmcid if verdicts.get(pmcid) == "already_merged"
    )
    if not passing_pmcids:
        raise SubmitError(f"PR #{pr_number} has no passing papers to split")
    if not failing_pmcids and not already_merged_pmcids:
        raise SubmitError(f"PR #{pr_number} has no failing or owner-flagged papers to split out")

    passing_set = set(passing_pmcids)
    for src_pid, dst_pid in cross_paper_renames:
        if (src_pid in passing_set) != (dst_pid in passing_set):
            raise SubmitError(
                f"PR #{pr_number} renames a file across passing and non-passing papers ({src_pid} -> {dst_pid})"
            )

    pr_body = pr_data.get("body")
    resolved_agent = _validate_single_line(
        agent if agent is not None else _extract_body_header_value(pr_body, "Agent"),
        "agent",
    )
    resolved_model = _validate_single_line(
        model if model is not None else _extract_body_header_value(pr_body, "Model"),
        "model",
    )
    preserved_playbook = _extract_playbook_line(pr_body)
    default_split_title: str | None = None
    if title is None and len(passing_pmcids) > 1:
        candidate = f"Split passing papers from PR #{pr_number}: {', '.join(passing_pmcids)}"
        if len(candidate) > MAX_TITLE_CHARS:
            candidate = f"Split passing papers from PR #{pr_number} ({len(passing_pmcids)} papers)"
        default_split_title = candidate
    resolved_title = format_batch_pr_title(passing_pmcids, title=title or default_split_title)
    resolved_body = format_batch_pr_body(
        passing_pmcids,
        resolved_agent,
        resolved_model,
        playbook=preserved_playbook,
        max_papers=max_papers,
    )

    split_hash = hashlib.sha256(",".join(passing_pmcids).encode("utf-8")).hexdigest()[:8]
    split_branch = f"split/pr-{pr_number}-{split_hash}"

    if dry_run:
        return {
            "status": "dry_run",
            "mode": "split_failing",
            "source_pr_number": pr_number,
            "checked_sha": checked_sha,
            "passing_pmcids": passing_pmcids,
            "failing_pmcids": failing_pmcids,
            "already_merged_pmcids": already_merged_pmcids,
            "paper_dirs": [folders_by_pmcid[p] for p in passing_pmcids],
            "branch": split_branch,
            "base": clean_base,
            "title": resolved_title,
            "body": resolved_body,
            "draft": True if draft else (False if ready else None),
            "pr_number": None,
            "pr_url": None,
            "pushed": False,
            "branch_updated": False,
        }

    # Fetch base and PR head from the target repo, then apply ONLY passing changed files.
    remote_source = f"https://github.com/{clean_repo}.git" if clean_repo is not None else "origin"
    _run_cmd_with_retry(
        ["git", "fetch", remote_source, "--", clean_base],
        cwd=repo_root,
        max_attempts=max_attempts,
        base_delay=base_delay,
        max_delay=max_delay,
    )
    base_fh = _run_git_once(["rev-parse", "--verify", "FETCH_HEAD^{commit}"], repo_root)
    if base_fh.returncode != 0:
        raise SubmitError(f"failed to resolve fetched base ref {clean_base!r} from {remote_source}")
    base_sha = base_fh.stdout.strip()

    _run_cmd_with_retry(
        ["git", "fetch", remote_source, "--", f"pull/{pr_number}/head"],
        cwd=repo_root,
        max_attempts=max_attempts,
        base_delay=base_delay,
        max_delay=max_delay,
    )
    fh_proc = _run_git_once(["rev-parse", "--verify", "FETCH_HEAD^{commit}"], repo_root)
    if fh_proc.returncode != 0:
        raise SubmitError(f"failed to resolve FETCH_HEAD for PR #{pr_number}")
    pr_head_sha = fh_proc.stdout.strip().lower()
    if pr_head_sha != checked_sha:
        raise SubmitError(
            f"PR #{pr_number} fetched commit {pr_head_sha[:12]} does not match gate-checked commit {checked_sha[:12]}; "
            "wait for the gate to re-run before splitting"
        )

    exists_proc = _run_git_once(["show-ref", "--verify", "--quiet", f"refs/heads/{split_branch}"], repo_root)
    if exists_proc.returncode == 0:
        raise SubmitError(f"split branch {split_branch!r} already exists; remove or checkout it before retrying")

    sym_proc = _run_git_once(["symbolic-ref", "--quiet", "--short", "HEAD"], repo_root)
    if sym_proc.returncode == 0 and sym_proc.stdout.strip():
        orig_ref: str | None = sym_proc.stdout.strip()
    else:
        rev_proc = _run_git_once(["rev-parse", "--verify", "HEAD^{commit}"], repo_root)
        orig_ref = rev_proc.stdout.strip() if rev_proc.returncode == 0 and rev_proc.stdout.strip() else None

    co_proc = _run_git_once(["checkout", "-b", split_branch, base_sha], repo_root)
    if co_proc.returncode != 0:
        raise SubmitError(f"git checkout -b {split_branch} failed: {(co_proc.stderr or co_proc.stdout).strip()}")

    committed = False
    try:
        apply_paths: list[str] = []
        remove_paths: list[str] = []
        for pmcid in passing_pmcids:
            for status, fname, prev_fname in files_by_pmcid[pmcid]:
                if status == "removed":
                    remove_paths.append(fname)
                elif status == "renamed":
                    if prev_fname:
                        remove_paths.append(prev_fname)
                    apply_paths.append(fname)
                elif status:
                    apply_paths.append(fname)
                elif _ref_exists_on_git(repo_root, pr_head_sha, fname):
                    apply_paths.append(fname)
                else:
                    remove_paths.append(fname)

        remove_paths = list(dict.fromkeys(remove_paths))
        apply_paths = list(dict.fromkeys(apply_paths))

        for i in range(0, len(remove_paths), 100):
            chunk = remove_paths[i : i + 100]
            rm_proc = _run_git_once(["--literal-pathspecs", "rm", "-f", "--ignore-unmatch", "--", *chunk], repo_root)
            if rm_proc.returncode != 0:
                raise SubmitError(f"git rm failed for split paths: {(rm_proc.stderr or rm_proc.stdout).strip()}")

        for i in range(0, len(apply_paths), 100):
            chunk = apply_paths[i : i + 100]
            restore_proc = _run_git_once(["--literal-pathspecs", "checkout", pr_head_sha, "--", *chunk], repo_root)
            if restore_proc.returncode != 0:
                raise SubmitError(
                    f"git checkout {pr_head_sha} -- passing files failed: {(restore_proc.stderr or restore_proc.stdout).strip()}"
                )

        expected_staged = set(apply_paths) | set(remove_paths)
        staged_proc = _run_git_once(["diff", "--cached", "--name-only", "--no-renames", "-z"], repo_root)
        if staged_proc.returncode != 0:
            raise SubmitError(f"git diff --cached failed: {(staged_proc.stderr or '').strip()}")
        for spath in [s for s in staged_proc.stdout.split("\0") if s]:
            if spath not in expected_staged:
                raise SubmitError(f"staged file {spath!r} is outside PR #{pr_number} passing files")

        has_staged = _run_git_once(["diff", "--cached", "--quiet"], repo_root)
        if has_staged.returncode == 0:
            raise SubmitError(f"PR #{pr_number} passing folders already match {clean_base}; nothing to split")
        if has_staged.returncode != 1:
            raise SubmitError(f"git diff --cached --quiet failed: {(has_staged.stderr or '').strip()}")

        commit_msg = (
            f"Split passing paper {passing_pmcids[0]} from PR #{pr_number}"
            if len(passing_pmcids) == 1
            else f"Split {len(passing_pmcids)} passing papers from PR #{pr_number}"
        )
        commit_proc = _run_git_once(["commit", "-m", commit_msg], repo_root)
        if commit_proc.returncode != 0:
            raise SubmitError(f"git commit failed: {(commit_proc.stderr or commit_proc.stdout).strip()}")
        committed = True
    finally:
        if not committed:
            _run_git_once(["reset", "--hard", "--quiet"], repo_root)
            if orig_ref is not None:
                _run_git_once(["checkout", "-q", orig_ref], repo_root)
                _run_git_once(["branch", "-D", split_branch], repo_root)

    passing_folders = [folders_by_pmcid[p] for p in passing_pmcids]
    return _push_and_upsert_pr(
        repo_root=repo_root,
        clean_base=clean_base,
        clean_repo=clean_repo,
        branch=split_branch,
        resolved_title=resolved_title,
        resolved_body=resolved_body,
        draft=draft,
        ready=ready,
        no_update_branch=no_update_branch,
        max_attempts=max_attempts,
        base_delay=base_delay,
        max_delay=max_delay,
        extra_result={
            "mode": "split_failing",
            "source_pr_number": pr_number,
            "checked_sha": checked_sha,
            "passing_pmcids": passing_pmcids,
            "failing_pmcids": failing_pmcids,
            "already_merged_pmcids": already_merged_pmcids,
            "paper_dirs": passing_folders,
        },
    )
