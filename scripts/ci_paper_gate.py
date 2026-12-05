#!/usr/bin/env python3
"""Trusted paper gate for Agents for Biology (KAN-187).

Subcommands:
  preflight  Stdlib-only early filter for issue_comment approval events.
  check      Full trusted paper check (runs in `gate` job on code from main).
  merge      Stdlib + git only re-verification, squash merge, and Pages dispatch.
  report     Stdlib-only label update and hardened sticky comment.
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

# Soft limits (exceeding any sends a passing entry to `flag` / `needs-owner`)
MAX_FILE_BYTES = 400_000
MAX_CLAIMS = 400
MAX_CITATIONS = 250
MAX_STRING_CHARS = 2_000

# Hard safety limits
MAX_FETCH_BLOB_BYTES = 1_048_576
MAX_PAPER_YAML_LINE_CHARS = 1_000
MAX_PR_BODY_CHARS = 65_536
MAX_YAML_DEPTH = 12
MAX_PR_FILES = 3_000
MAX_PR_COMMITS = 50
MAX_SUMMARY_B64_BYTES = 32_768
MAX_COMMENT_CHARS = 60_000
CHECK_PAPER_TIMEOUT_S = 120
GIT_TIMEOUT_S = 60
API_TIMEOUT_S = 30
GHOST_USER_ID = 10137
GHOST_USER_LOGIN = "ghost"

ENTRY_FILES = ("paper.yaml", "experiments.yaml", "claims.yaml")
ALLOWED_ACCESS_STATUSES = ("open_access_reuse", "free_to_read_no_reuse")
VALID_VERDICTS = ("merge", "suggest", "flag", "tooling", "fail")
GATE_LABELS = ("checked", "suggestion", "needs-owner")
STICKY_MARKER = "<!-- a4b-paper-gate -->"

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$")
LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
B64_RE = re.compile(r"^[A-Za-z0-9+/=]*$")
PAPER_PATH_RE = re.compile(r"^papers/([^/]+)/(PMC[0-9]{1,12})/(paper|experiments|claims)\.yaml$")
APPROVE_RE = re.compile(r"^a4b-approve ([0-9a-f]{40})$")
BODY_PAPER_RE = re.compile(r"(?i)^[ \t]*Paper:[ \t]*(PMC[0-9]{1,12})[ \t]*$")
BODY_BLOCKED_RE = re.compile(r"(?i)^[ \t]*Blocked(?:[ \t]*\([^)]*\))?:(.*)$")
BACKTICK_RUN_RE = re.compile(r"`+")
MENTION_RE = re.compile(r"@(?=[A-Za-z0-9_-])")

# Fixed-pattern per-line scalar extractors for stdlib-only main-side duplicate checks in `merge`.
_YAML_SCALAR_RE = {
    "pmcid": re.compile(r"^pmcid:[ \t]*(.*)$"),
    "pmid": re.compile(r"^pmid:[ \t]*(.*)$"),
    "doi": re.compile(r"^doi:[ \t]*(.*)$"),
    "paper_id": re.compile(r"^paper_id:[ \t]*(.*)$"),
    "contributor": re.compile(r"^[ \t]+contributor:[ \t]*(.*)$"),
}


class GateError(RuntimeError):
    """Unrecoverable operational failure (bad inputs, API failure, rate limit)."""


@dataclass
class FileClassification:
    kind: str  # "new" | "edit" | "tooling" | "flag" | "fail"
    pmcid: str = ""
    shard: str = ""
    folder: str = ""
    files_by_name: dict[str, dict[str, Any]] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- validators & outputs


def validate_repo(repo: str) -> str:
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo):
        raise GateError(f"invalid repository name: {repo!r}")
    return repo


def validate_sha(sha: str) -> str:
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise GateError(f"invalid 40-hex commit SHA: {sha!r}")
    return sha


def validate_pmcid(pmcid: str) -> str:
    if not isinstance(pmcid, str) or not PMCID_RE.fullmatch(pmcid):
        raise GateError(f"invalid PMCID: {pmcid!r}")
    return pmcid


def validate_login(login: Any) -> str | None:
    if not isinstance(login, str) or not LOGIN_RE.fullmatch(login):
        return None
    return login


def validate_positive_int(raw: Any, label: str) -> int:
    if isinstance(raw, bool):
        raise GateError(f"{label} must be a positive integer")
    try:
        val = int(str(raw).strip())
    except ValueError as exc:
        raise GateError(f"{label} must be a positive integer, got {raw!r}") from exc
    if val <= 0:
        raise GateError(f"{label} must be > 0, got {val}")
    return val


def encode_summary(summary: dict[str, Any]) -> str:
    raw = json.dumps(summary, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    b64 = base64.b64encode(raw).decode("ascii")
    if len(b64) <= MAX_SUMMARY_B64_BYTES:
        return b64
    trimmed = {
        "verdict": summary.get("verdict"),
        "mode": summary.get("mode"),
        "pmcid": summary.get("pmcid"),
        "reasons": [str(r)[:300] for r in (summary.get("reasons") or [])[:25]],
        "truncated": True,
    }
    b64 = base64.b64encode(json.dumps(trimmed, ensure_ascii=True, separators=(",", ":")).encode("utf-8")).decode("ascii")
    if len(b64) > MAX_SUMMARY_B64_BYTES:
        b64 = base64.b64encode(
            json.dumps({"verdict": summary.get("verdict"), "truncated": True}, ensure_ascii=True).encode("utf-8")
        ).decode("ascii")
    return b64


def decode_summary(b64: str) -> dict[str, Any]:
    if not isinstance(b64, str) or len(b64) > MAX_SUMMARY_B64_BYTES or not B64_RE.fullmatch(b64):
        raise GateError("invalid summary_b64 token")
    try:
        data = json.loads(base64.b64decode(b64.encode("ascii"), validate=True).decode("utf-8"))
    except Exception as exc:
        raise GateError(f"could not decode summary_b64: {exc}") from exc
    if not isinstance(data, dict):
        raise GateError("decoded summary_b64 must be a JSON object")
    return data


def validate_output_token(key: str, value: str) -> str:
    if not isinstance(value, str) or "\n" in value or "\r" in value or "<<" in value:
        raise GateError(f"unsafe output value for {key!r}")
    if key == "verdict":
        if value not in VALID_VERDICTS:
            raise GateError(f"invalid verdict token: {value!r}")
    elif key == "checked_sha":
        if value != "" and not SHA_RE.fullmatch(value):
            raise GateError(f"invalid checked_sha token: {value!r}")
    elif key == "pmcid":
        if value != "" and not PMCID_RE.fullmatch(value):
            raise GateError(f"invalid pmcid token: {value!r}")
    elif key == "summary_b64":
        if len(value) > MAX_SUMMARY_B64_BYTES or not B64_RE.fullmatch(value):
            raise GateError("invalid summary_b64 output token")
    elif key in ("proceed", "merged", "pages_dispatched"):
        if value not in ("true", "false"):
            raise GateError(f"invalid boolean token for {key!r}: {value!r}")
    else:
        raise GateError(f"unknown output key: {key!r}")
    return value


def write_github_output(output_path: str | Path | None, values: dict[str, str]) -> None:
    if not output_path:
        return
    lines = [f"{k}={validate_output_token(k, v)}\n" for k, v in values.items()]
    with open(output_path, "a", encoding="utf-8") as fh:
        fh.writelines(lines)


# ---------------------------------------------------------------- GitHub REST API client


class GitHubAPI:
    def __init__(self, repo: str, token: str | None = None, base_url: str = "https://api.github.com") -> None:
        self.repo = validate_repo(repo)
        self.token = token
        self.base_url = base_url.rstrip("/")

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
        url = f"{self.base_url}{path}"
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "a4b-paper-gate",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=API_TIMEOUT_S) as resp:
                raw = resp.read()
                parsed = json.loads(raw.decode("utf-8")) if raw else None
                return resp.status, parsed
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code in (403, 429) and "rate limit" in err_body.lower():
                raise GateError(f"GitHub API rate limit exceeded on {method} {path}: {exc.code}") from exc
            raise GateError(f"GitHub API {method} {path} failed with HTTP {exc.code}: {err_body[:400]}") from exc
        except OSError as exc:
            raise GateError(f"GitHub API {method} {path} network error: {exc}") from exc

    def get_pr(self, pr_number: int) -> dict[str, Any]:
        _, data = self.request("GET", f"/repos/{self.repo}/pulls/{pr_number}")
        if not isinstance(data, dict):
            raise GateError("unexpected pull request response")
        return data

    def list_pr_files(self, pr_number: int, max_files: int = MAX_PR_FILES) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        page = 1
        while True:
            _, batch = self.request("GET", f"/repos/{self.repo}/pulls/{pr_number}/files?per_page=100&page={page}")
            if not isinstance(batch, list):
                raise GateError("unexpected pull request files response")
            if not batch:
                break
            files.extend(batch)
            if len(files) > max_files:
                return files
            if len(batch) < 100:
                break
            page += 1
        return files

    def get_comment(self, comment_id: int) -> dict[str, Any]:
        _, data = self.request("GET", f"/repos/{self.repo}/issues/comments/{comment_id}")
        if not isinstance(data, dict):
            raise GateError("unexpected comment response")
        return data

    def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
        validate_sha(commit_sha)
        _, data = self.request("GET", f"/repos/{self.repo}/commits/{commit_sha}/pulls")
        if not isinstance(data, list):
            raise GateError("unexpected commit pulls response")
        return data

    def get_commit(self, commit_sha: str) -> dict[str, Any]:
        validate_sha(commit_sha)
        _, data = self.request("GET", f"/repos/{self.repo}/commits/{commit_sha}")
        if not isinstance(data, dict):
            raise GateError("unexpected commit response")
        return data

    def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
        validate_sha(sha)
        _, data = self.request(
            "PUT",
            f"/repos/{self.repo}/pulls/{pr_number}/merge",
            {"merge_method": "squash", "sha": sha, "commit_title": title, "commit_message": message},
        )
        if not isinstance(data, dict) or not data.get("merged"):
            raise GateError(f"merge API did not confirm merge: {data!r}")
        return data

    def dispatch_pages(self, ref: str = "main") -> None:
        self.request("POST", f"/repos/{self.repo}/actions/workflows/pages.yml/dispatches", {"ref": ref})

    def list_issue_labels(self, pr_number: int) -> list[str]:
        _, data = self.request("GET", f"/repos/{self.repo}/issues/{pr_number}/labels")
        if not isinstance(data, list):
            return []
        return [str(lb.get("name")) for lb in data if isinstance(lb, dict) and lb.get("name")]

    def add_labels(self, pr_number: int, labels: list[str]) -> None:
        if labels:
            self.request("POST", f"/repos/{self.repo}/issues/{pr_number}/labels", {"labels": labels})

    def remove_label(self, pr_number: int, label: str) -> None:
        encoded = urllib.parse.quote(label, safe="")
        try:
            self.request("DELETE", f"/repos/{self.repo}/issues/{pr_number}/labels/{encoded}")
        except GateError as exc:
            if "HTTP 404" not in str(exc):
                raise

    def list_issue_comments(self, pr_number: int) -> list[dict[str, Any]]:
        comments: list[dict[str, Any]] = []
        page = 1
        while True:
            _, batch = self.request("GET", f"/repos/{self.repo}/issues/{pr_number}/comments?per_page=100&page={page}")
            if not isinstance(batch, list) or not batch:
                break
            comments.extend(batch)
            if len(batch) < 100 or page >= 10:
                break
            page += 1
        return comments

    def create_comment(self, pr_number: int, body: str) -> dict[str, Any]:
        _, data = self.request("POST", f"/repos/{self.repo}/issues/{pr_number}/comments", {"body": body})
        return data if isinstance(data, dict) else {}

    def update_comment(self, comment_id: int, body: str) -> dict[str, Any]:
        _, data = self.request("PATCH", f"/repos/{self.repo}/issues/comments/{comment_id}", {"body": body})
        return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------- pure checks & scanners


FORBIDDEN_EXTRA_CODEPOINTS = frozenset({0x034F, 0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800})
FORBIDDEN_UNICODE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Zl", "Zp", "Cn"})


def scan_raw_bytes(filename: str, raw: bytes) -> list[str]:
    """Refuse non-UTF-8 and Unicode Cc (except newline), Cf, Cs, Co, Zl, Zp, Cn, variation selectors, and invisible fillers."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [f"{filename}: invalid UTF-8 at byte {exc.start} ({exc.reason})"]
    problems: list[str] = []
    line = 1
    col = 0
    for ch in text:
        if ch == "\n":
            line += 1
            col = 0
            continue
        col += 1
        cp = ord(ch)
        cat = unicodedata.category(ch)
        is_vs = (0xFE00 <= cp <= 0xFE0F) or (0xE0100 <= cp <= 0xE01EF)
        is_extra = cp in FORBIDDEN_EXTRA_CODEPOINTS
        if cat in FORBIDDEN_UNICODE_CATEGORIES or is_vs or is_extra:
            kind = "variation selector" if is_vs else "invisible filler" if is_extra else f"category {cat}"
            problems.append(f"{filename}:{line}:{col}: forbidden character U+{cp:04X} ({kind})")
            if len(problems) >= 10:
                problems.append(f"{filename}: further forbidden characters omitted")
                break
    return problems


def yaml_max_depth(obj: Any, current: int = 0) -> int:
    if isinstance(obj, dict):
        if not obj:
            return current + 1
        return max(yaml_max_depth(v, current + 1) for v in obj.values())
    if isinstance(obj, list):
        if not obj:
            return current + 1
        return max(yaml_max_depth(v, current + 1) for v in obj)
    return current


def classify_pr_files(
    files: list[dict[str, Any]],
    changed_files_count: int,
    repo_root: Path,
) -> FileClassification:
    """Classify the PR file list per ci_trusted_design.md §3.1 step 2 and §3.3."""
    if changed_files_count > MAX_PR_FILES or len(files) > MAX_PR_FILES:
        return FileClassification("fail", reasons=[f"pull request changes more than {MAX_PR_FILES} files"])
    if not files:
        return FileClassification("fail", reasons=["pull request has no changed files"])
    if len(files) != changed_files_count:
        return FileClassification(
            "fail",
            reasons=[f"pull request reports {changed_files_count} changed files but API returned {len(files)}"],
        )

    filenames = [str(f.get("filename") or "") for f in files]
    under_papers = [p for p in filenames if p.startswith("papers/")]
    outside_papers = [p for p in filenames if not p.startswith("papers/")]

    if not under_papers:
        return FileClassification("tooling", reasons=["no paths under papers/; tooling pull request"])
    if outside_papers:
        return FileClassification(
            "fail",
            reasons=[f"mixes paper entry with non-paper path(s): {', '.join(outside_papers[:5])}"],
        )

    folders: set[tuple[str, str]] = set()
    by_name: dict[str, dict[str, Any]] = {}
    statuses: set[str] = set()
    for f in files:
        path = str(f.get("filename") or "")
        status = str(f.get("status") or "")
        statuses.add(status)
        if status in ("removed", "renamed"):
            return FileClassification("flag", reasons=[f"file {path} has status {status!r}; deletions and renames need owner"])
        m = PAPER_PATH_RE.fullmatch(path)
        if not m:
            return FileClassification(
                "fail",
                reasons=[f"invalid paper entry path {path!r}; expected papers/<PMCID[:7]>/<PMCID>/{{paper,experiments,claims}}.yaml"],
            )
        shard, pmcid, stem = m.group(1), m.group(2), m.group(3)
        if shard != pmcid[:7]:
            return FileClassification(
                "fail",
                reasons=[f"shard {shard!r} does not match {pmcid[:7]!r} for {pmcid}"],
            )
        folders.add((shard, pmcid))
        by_name[f"{stem}.yaml"] = f

    if len(folders) != 1:
        return FileClassification("fail", reasons=["pull request touches more than one paper folder"])

    shard, pmcid = next(iter(folders))
    rel_folder = f"papers/{shard}/{pmcid}"
    folder_exists_on_main = (repo_root / rel_folder).exists()

    if statuses == {"added"}:
        if changed_files_count != 3 or set(by_name) != set(ENTRY_FILES):
            return FileClassification(
                "fail",
                pmcid=pmcid,
                shard=shard,
                folder=rel_folder,
                reasons=[f"new entry must add exactly {list(ENTRY_FILES)}"],
            )
        if folder_exists_on_main:
            return FileClassification(
                "fail",
                pmcid=pmcid,
                shard=shard,
                folder=rel_folder,
                reasons=[f"{rel_folder} already exists on main"],
            )
        return FileClassification("new", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

    if statuses == {"modified"}:
        if not (1 <= len(by_name) <= 3):
            return FileClassification("fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=["invalid edit file count"])
        if not folder_exists_on_main:
            return FileClassification(
                "fail",
                pmcid=pmcid,
                shard=shard,
                folder=rel_folder,
                reasons=[f"edit target {rel_folder} does not exist on main"],
            )
        return FileClassification("edit", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

    return FileClassification(
        "fail",
        pmcid=pmcid,
        shard=shard,
        folder=rel_folder,
        reasons=[f"unsupported file status combination: {sorted(statuses)}"],
    )


def _norm_doi(value: str | None) -> str | None:
    if not value:
        return None
    s = re.sub(r"(?i)^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value.strip())
    return s.lower() if s else None


def check_paper_yaml_line_lengths(raw_text: str) -> list[str]:
    """Refuse any paper.yaml line longer than MAX_PAPER_YAML_LINE_CHARS."""
    for lineno, line in enumerate(raw_text.splitlines(), 1):
        if len(line) > MAX_PAPER_YAML_LINE_CHARS:
            return [f"paper.yaml:{lineno}: line length {len(line)} exceeds {MAX_PAPER_YAML_LINE_CHARS}-char limit"]
    return []


def extract_paper_ids_regex(raw_text: str) -> dict[str, str | None]:
    """Linear line-by-line scalar extraction from paper.yaml (used by stdlib-only `merge`)."""
    out: dict[str, str | None] = {k: None for k in _YAML_SCALAR_RE}
    found: set[str] = set()
    for line in raw_text.splitlines():
        if not line or ":" not in line or len(line) > MAX_PAPER_YAML_LINE_CHARS:
            continue
        for key, pat in _YAML_SCALAR_RE.items():
            if key in found:
                continue
            m = pat.match(line)
            if not m:
                continue
            rest = m.group(1)
            if "#" in rest:
                rest = rest.split("#", 1)[0]
            rest = rest.strip(" \t")
            if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in ("'", '"'):
                rest = rest[1:-1].strip(" \t")
            if "'" in rest or '"' in rest:
                continue
            out[key] = None if rest in ("", "null", "None", "~") else rest
            found.add(key)
            break
        if len(found) == len(_YAML_SCALAR_RE):
            break
    return out


def _extract_paper_ids_yaml(raw_text: str) -> dict[str, str | None]:
    """Parse paper.yaml with PyYAML (used by `gate` to inspect trusted main entries)."""
    import yaml

    doc = yaml.safe_load(raw_text)
    if not isinstance(doc, dict):
        return {k: None for k in _YAML_SCALAR_RE}
    prov = doc.get("provenance")
    contributor = prov.get("contributor") if isinstance(prov, dict) else None

    def _as_str(val: Any) -> str | None:
        if val is None or isinstance(val, (bool, dict, list)):
            return None
        s = str(val).strip()
        return s or None

    return {
        "pmcid": _as_str(doc.get("pmcid")),
        "pmid": _as_str(doc.get("pmid")),
        "doi": _as_str(doc.get("doi")),
        "paper_id": _as_str(doc.get("paper_id")),
        "contributor": _as_str(contributor),
    }


def _extract_paper_ids_yaml_safe(raw_text: str, label: str) -> dict[str, str | None]:
    """Parse paper.yaml with PyYAML, warning and falling back to regex if a stored file is malformed."""
    import yaml

    try:
        return _extract_paper_ids_yaml(raw_text)
    except (yaml.YAMLError, RecursionError) as exc:
        print(
            f"::warning::could not YAML-parse stored {label} ({type(exc).__name__}: {exc}); "
            "falling back to regex scan",
            file=sys.stderr,
        )
        return extract_paper_ids_regex(raw_text)


def find_duplicate_ids_on_main(
    repo_root: Path,
    pmcid: str,
    pmid: str | None,
    doi: str | None,
    *,
    exclude_folder: str | None = None,
    use_yaml: bool = False,
) -> list[str]:
    papers_root = repo_root / "papers"
    if not papers_root.is_dir():
        return []
    target_pmid = pmid.strip() if isinstance(pmid, str) and pmid.strip() else None
    target_doi = _norm_doi(doi) if isinstance(doi, str) else None
    problems: list[str] = []
    for paper_yaml in sorted(papers_root.rglob("paper.yaml")):
        rel_dir = paper_yaml.parent.relative_to(repo_root).as_posix()
        if exclude_folder and rel_dir == exclude_folder:
            continue
        raw_text = paper_yaml.read_text(encoding="utf-8", errors="replace")
        ids = (
            _extract_paper_ids_yaml_safe(raw_text, f"{rel_dir}/paper.yaml")
            if use_yaml
            else extract_paper_ids_regex(raw_text)
        )
        if ids.get("pmcid") == pmcid or paper_yaml.parent.name == pmcid:
            problems.append(f"duplicate pmcid {pmcid} already exists in {rel_dir}")
        if target_pmid and ids.get("pmid") == target_pmid:
            problems.append(f"duplicate pmid {target_pmid} already exists in {rel_dir}")
        if target_doi and _norm_doi(ids.get("doi")) == target_doi:
            problems.append(f"duplicate doi {target_doi} already exists in {rel_dir}")
    return problems


def parse_approval_comment(comment: dict[str, Any], expected_head_sha: str) -> tuple[bool, str]:
    """Validate an approval comment per ci_trusted_design.md §3.3."""
    created = comment.get("created_at")
    updated = comment.get("updated_at")
    if not created or created != updated:
        return False, "approval comment was edited after creation"
    body = comment.get("body")
    if not isinstance(body, str):
        return False, "approval comment has no body"
    m = APPROVE_RE.fullmatch(body.strip("\r\n"))
    if not m:
        return False, "comment does not match `a4b-approve <40-hex SHA>`"
    if m.group(1) != expected_head_sha:
        return False, "approval SHA does not match current pull request head"
    return True, "ok"


def check_body_rules(body: str | None, pmcid: str) -> list[str]:
    """Verify PR body is within length cap, has matching `Paper: <PMCID>`, and has no active `Blocked:` reason."""
    text = body or ""
    if len(text) > MAX_PR_BODY_CHARS:
        return [f"PR body length {len(text)} exceeds {MAX_PR_BODY_CHARS}-char limit"]
    m_paper: re.Match[str] | None = None
    m_blocked: re.Match[str] | None = None
    for raw_line in text.split("\n"):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if m_paper is None:
            m_paper = BODY_PAPER_RE.match(line)
        if m_blocked is None:
            m_blocked = BODY_BLOCKED_RE.match(line)
        if m_paper is not None and m_blocked is not None:
            break
    problems: list[str] = []
    if not m_paper or m_paper.group(1) != pmcid:
        problems.append(f"PR body must contain `Paper: {pmcid}`")
    if m_blocked and m_blocked.group(1).strip(" \t").lower() not in ("", "no", "none"):
        problems.append("PR body reports a `Blocked:` reason; resolve it or remove the line / set `Blocked: none`")
    return problems


def _validate_commits_count(pr: dict[str, Any]) -> str | None:
    """Fail closed when the pull request API `commits` count is missing, invalid, or exceeds MAX_PR_COMMITS."""
    commits_count = pr.get("commits")
    if isinstance(commits_count, bool) or not isinstance(commits_count, int) or commits_count <= 0:
        return f"pull request commit count is missing or invalid ({commits_count!r})"
    if commits_count > MAX_PR_COMMITS:
        return f"pull request has {commits_count} commits, above the {MAX_PR_COMMITS}-commit limit"
    return None


def _max_string_len(obj: Any) -> int:
    if isinstance(obj, str):
        return len(obj)
    if isinstance(obj, dict):
        best = 0
        for k, v in obj.items():
            if isinstance(k, str):
                best = max(best, len(k))
            best = max(best, _max_string_len(v))
        return best
    if isinstance(obj, list):
        return max((_max_string_len(v) for v in obj), default=0)
    return 0


def check_soft_limits(raw_blobs: dict[str, bytes], docs: dict[str, Any]) -> list[str]:
    """Check owner-ruled auto-merge limits (400 KB/file, 400 claims, etc.)."""
    reasons: list[str] = []
    for name, raw in raw_blobs.items():
        if len(raw) > MAX_FILE_BYTES:
            reasons.append(f"{name} is {len(raw)} bytes, above the {MAX_FILE_BYTES}-byte auto-merge limit")
    claims_doc = docs.get("claims") or {}
    claims_list = claims_doc.get("claims") if isinstance(claims_doc, dict) else []
    if isinstance(claims_list, list) and len(claims_list) > MAX_CLAIMS:
        reasons.append(f"entry has {len(claims_list)} claims, above the {MAX_CLAIMS}-claim auto-merge limit")
    citations = claims_doc.get("citations") if isinstance(claims_doc, dict) else []
    if isinstance(citations, list) and len(citations) > MAX_CITATIONS:
        reasons.append(f"entry has {len(citations)} citations, above the {MAX_CITATIONS}-citation auto-merge limit")
    for name, doc in docs.items():
        max_len = _max_string_len(doc)
        if max_len > MAX_STRING_CHARS:
            reasons.append(f"{name}.yaml has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit")
    paper_doc = docs.get("paper") or {}
    if isinstance(paper_doc, dict) and paper_doc.get("kind") == "research":
        text_claims = sum(
            1 for c in (claims_list or [])
            if isinstance(c, dict) and c.get("rests_on") in ("text", "both")
        )
        if text_claims == 0:
            reasons.append("research entry has no claim resting on text")
    return reasons


# ---------------------------------------------------------------- bare git fetch & ownership


def _git(
    cwd: Path,
    *args: str,
    check: bool = True,
    no_lazy_fetch: bool = True,
    timeout: float = GIT_TIMEOUT_S,
) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ)
    if no_lazy_fetch:
        env["GIT_NO_LAZY_FETCH"] = "1"
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            check=check,
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        sub = args[0] if args else "command"
        raise GateError(f"git {sub} timed out after {timeout}s") from exc


def fetch_and_verify_blobs(
    remote_url: str,
    pr_number: int,
    head_sha: str,
    classification: FileClassification,
    repo_root: Path,
    *,
    allow_local_remote: bool = False,
) -> tuple[dict[str, bytes] | None, list[str]]:
    """Bare fetch PR head (blobless for graph/diff, then depth-1 blob-limited for the 3 blobs) and verify."""
    with tempfile.TemporaryDirectory(prefix="a4b_bare_") as tmp:
        bare = Path(tmp) / "bare.git"
        bare.mkdir()
        _git(bare, "init", "--bare", "-q")
        proto_args = [] if allow_local_remote else ["-c", "protocol.file.allow=never"]
        fetch_cmd = [
            *proto_args,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--filter=blob:none",
            remote_url,
            f"refs/pull/{pr_number}/head",
        ]
        proc = _git(bare, *fetch_cmd, check=False, no_lazy_fetch=False)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            return None, [f"bare git fetch failed: {err[:300]}"]

        fetched_sha = _git(bare, "rev-parse", "FETCH_HEAD").stdout.decode("ascii").strip()
        if fetched_sha != head_sha:
            return None, [f"FETCH_HEAD {fetched_sha} does not match expected head SHA {head_sha}"]

        # Load trusted main history (blobless) for BOTH new and edit to verify a unique merge-base,
        # compute the real changed-path set from git (not just the API list), and block criss-cross / 3-way bypasses.
        main_fetch = _git(
            bare,
            "-c",
            "protocol.file.allow=always",
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--filter=blob:none",
            str(repo_root),
            "HEAD:refs/heads/trusted_main",
            check=False,
            no_lazy_fetch=False,
        )
        if main_fetch.returncode != 0:
            return None, ["could not load trusted main history for merge-base check"]

        mb_proc = _git(bare, "merge-base", "--all", head_sha, "refs/heads/trusted_main", check=False)
        bases = [line.strip() for line in mb_proc.stdout.decode("ascii", errors="replace").splitlines() if line.strip()]
        if mb_proc.returncode != 0 or not bases:
            shallow = _git(repo_root, "rev-parse", "--is-shallow-repository", check=False)
            if shallow.returncode == 0 and shallow.stdout.decode("ascii", errors="replace").strip() == "true":
                return None, ["main history unavailable (shallow checkout)"]
            return None, ["could not determine merge-base with main; update your branch from main"]
        if len(bases) != 1:
            return None, ["your branch has more than one merge base with main; merge main into it"]
        merge_base = bases[0]

        diff_proc = _git(bare, "diff", "--name-only", "-z", "--no-renames", merge_base, head_sha, check=False)
        if diff_proc.returncode != 0:
            return None, ["could not compute changed paths from git merge-base"]
        git_changed = [p for p in diff_proc.stdout.decode("utf-8", errors="surrogateescape").split("\0") if p]
        allowed_folder_paths = {f"{classification.folder}/{name}" for name in ENTRY_FILES}
        outside_git = [p for p in git_changed if p not in allowed_folder_paths]
        if not git_changed or outside_git:
            return None, [
                f"git diff from merge-base touches disallowed path(s): {', '.join(outside_git[:5]) or 'none'}"
            ]
        api_paths = {str(f.get("filename") or "") for f in classification.files_by_name.values()}
        if set(git_changed) != api_paths:
            return None, ["git diff from merge-base does not match pull request API file list; update your branch from main"]

        if classification.kind == "new":
            at_base = _git(bare, "rev-parse", "--verify", f"{merge_base}:{classification.folder}", check=False)
            if at_base.returncode == 0:
                return None, [f"{classification.folder} already exists at merge-base"]
            at_main = _git(bare, "rev-parse", "--verify", f"refs/heads/trusted_main:{classification.folder}", check=False)
            if at_main.returncode == 0:
                return None, [f"{classification.folder} already exists on main"]
        else:
            for name in ENTRY_FILES:
                base_blob = _git(bare, "rev-parse", f"{merge_base}:{classification.folder}/{name}", check=False)
                main_blob = _git(bare, "rev-parse", f"refs/heads/trusted_main:{classification.folder}/{name}", check=False)
                if base_blob.returncode != 0 or main_blob.returncode != 0:
                    return None, [f"{name}: missing at merge-base or main; update your branch from main"]
                if base_blob.stdout.strip() != main_blob.stdout.strip():
                    return None, [f"{name}: changed on main since this branch diverged; update your branch from main"]

        # Fetch only the tip commit's blobs (bounded by depth=1 and blob:limit) to read the 3 entry files.
        head_bare = Path(tmp) / "head_bare.git"
        head_bare.mkdir()
        _git(head_bare, "init", "--bare", "-q")
        head_fetch = _git(
            head_bare,
            *proto_args,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--depth=1",
            f"--filter=blob:limit={MAX_FETCH_BLOB_BYTES}",
            remote_url,
            f"refs/pull/{pr_number}/head",
            check=False,
            no_lazy_fetch=False,
        )
        if head_fetch.returncode != 0:
            err = head_fetch.stderr.decode("utf-8", errors="replace").strip()
            return None, [f"head blob fetch failed: {err[:300]}"]
        head_fetched_sha = _git(head_bare, "rev-parse", "FETCH_HEAD").stdout.decode("ascii").strip()
        if head_fetched_sha != head_sha:
            return None, [f"FETCH_HEAD {head_fetched_sha} does not match expected head SHA {head_sha}"]

        ls_proc = _git(
            head_bare,
            "ls-tree",
            "-l",
            head_sha,
            "--",
            f"{classification.folder}/",
            check=False,
        )
        if ls_proc.returncode != 0:
            return None, [f"git ls-tree failed for {classification.folder}"]

        entries: dict[str, tuple[str, str, str, int]] = {}
        for line in ls_proc.stdout.decode("utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            meta, path = line.split("\t", 1)
            parts = meta.split()
            if len(parts) != 4:
                return None, [f"unexpected ls-tree line: {line!r}"]
            mode, obj_type, blob_sha, size_str = parts
            if not path.startswith(f"{classification.folder}/"):
                return None, [f"unexpected tree path {path!r}"]
            name = path[len(classification.folder) + 1 :]
            if "/" in name:
                return None, [f"nested path {path!r} is not allowed"]
            if mode != "100644" or obj_type != "blob":
                return None, [f"{path}: must be a regular blob of mode 100644 (got mode={mode}, type={obj_type})"]
            if size_str == "-" or not size_str.isdigit():
                return None, [f"{path}: missing blob size (possibly over {MAX_FETCH_BLOB_BYTES} bytes)"]
            size = int(size_str)
            if size > MAX_FETCH_BLOB_BYTES:
                return None, [f"{path}: size {size} exceeds hard limit {MAX_FETCH_BLOB_BYTES} bytes"]
            entries[name] = (mode, obj_type, blob_sha, size)

        if set(entries) != set(ENTRY_FILES):
            return None, [f"{classification.folder}: expected exact files {list(ENTRY_FILES)}, found {sorted(entries)}"]

        # Verify API blob SHAs and main's unchanged blob SHAs (for edits)
        for name in ENTRY_FILES:
            _, _, blob_sha, _ = entries[name]
            if name in classification.files_by_name:
                api_sha = classification.files_by_name[name].get("sha")
                if api_sha and api_sha != blob_sha:
                    return None, [f"{name}: blob SHA {blob_sha} does not match pull request API SHA {api_sha}"]
            elif classification.kind == "edit":
                main_sha_proc = _git(repo_root, "rev-parse", f"HEAD:{classification.folder}/{name}", check=False)
                if main_sha_proc.returncode != 0:
                    return None, [f"{name}: could not resolve blob on main"]
                main_sha = main_sha_proc.stdout.decode("ascii").strip()
                if blob_sha != main_sha:
                    return None, [f"{name}: differs from main; update your branch from main"]

        # Read blobs with lazy fetch disabled (GIT_NO_LAZY_FETCH=1)
        raw_blobs: dict[str, bytes] = {}
        for name in ENTRY_FILES:
            _, _, blob_sha, _ = entries[name]
            exists = _git(head_bare, "cat-file", "-e", blob_sha, check=False)
            if exists.returncode != 0:
                return None, [f"{name}: blob omitted by size filter (exceeds {MAX_FETCH_BLOB_BYTES} bytes)"]
            cat = _git(head_bare, "cat-file", "blob", blob_sha, check=False)
            if cat.returncode != 0:
                return None, [f"{name}: could not read blob {blob_sha}"]
            if len(cat.stdout) > MAX_FETCH_BLOB_BYTES:
                return None, [f"{name}: blob size exceeds {MAX_FETCH_BLOB_BYTES} bytes"]
            raw_blobs[name] = cat.stdout

        return raw_blobs, []


def _is_ghost_user(user: Any) -> bool:
    if not isinstance(user, dict):
        return False
    uid = user.get("id")
    login = user.get("login")
    return uid == GHOST_USER_ID or (isinstance(login, str) and login.lower() == GHOST_USER_LOGIN)


def lookup_original_contributor_id(api: GitHubAPI, repo_root: Path, folder: str) -> int | None:
    """Find the numeric GitHub user.id of the merged PR whose merge_commit_sha added folder/paper.yaml on main."""
    proc = _git(repo_root, "log", "--diff-filter=A", "--format=%H", "-n", "1", "--", f"{folder}/paper.yaml", check=False)
    if proc.returncode != 0:
        return None
    commit_sha = proc.stdout.decode("ascii", errors="replace").strip()
    if not SHA_RE.fullmatch(commit_sha):
        return None
    pulls = api.list_commit_pulls(commit_sha)
    merged_prs = [
        p for p in pulls
        if isinstance(p, dict) and p.get("merged_at") and p.get("merge_commit_sha") == commit_sha
    ]
    if not merged_prs:
        return None
    user = merged_prs[0].get("user")
    if _is_ghost_user(user):
        return None
    if isinstance(user, dict) and isinstance(user.get("id"), int):
        return user["id"]
    return None


# ---------------------------------------------------------------- comment rendering


def _safe_fence(text: str) -> str:
    longest = max((len(m.group(0)) for m in BACKTICK_RUN_RE.finditer(text)), default=0)
    return "`" * max(3, longest + 1)


def _break_mentions(text: str) -> str:
    return MENTION_RE.sub("`@`", text)


def render_sticky_comment(verdict: str, pmcid: str, checked_sha: str, summary: dict[str, Any]) -> str:
    """Render a hardened sticky comment with safe fencing, broken @-mentions, and size cap."""
    mode = summary.get("mode") or "entry"
    reasons = [str(r) for r in (summary.get("reasons") or [])]
    merged = summary.get("merged") is True

    if verdict == "merge" and summary.get("post_merge_failed"):
        headline = f"**Merged, but post-merge check failed** (`{pmcid}`, `{checked_sha[:12]}`)."
    elif verdict == "merge" and merged:
        headline = f"**Paper gate passed and merged** (`{pmcid}`, `{checked_sha[:12]}`)."
    elif verdict == "merge":
        headline = f"**Paper gate passed** (`{pmcid}`, `{checked_sha[:12]}`)."
    elif verdict == "suggest":
        headline = (
            f"**Suggestion passed checks** (`{pmcid}`, `{checked_sha[:12]}`).\n\n"
            f"The original contributor (or repository owner) can approve and merge this exact commit by commenting:\n\n"
            f"```text\na4b-approve {checked_sha}\n```"
        )
    elif verdict == "flag":
        headline = f"**Needs owner review** (`{pmcid or 'paper entry'}`, `{checked_sha[:12]}`)."
    else:
        headline = f"**Paper gate failed** (`{pmcid or 'pull request'}`, `{checked_sha[:12]}`)."

    parts = [STICKY_MARKER, headline]
    if reasons:
        detail_text = "\n".join(f"- {_break_mentions(r)}" for r in reasons)
        fence = _safe_fence(detail_text)
        parts.append(f"{fence}text\n{detail_text}\n{fence}")
    if summary.get("not_checked"):
        parts.append("If Europe PMC was temporarily unavailable, close and reopen this pull request to re-run the check.")
    if summary.get("pages_dispatch_failed"):
        parts.append("Note: automatic site rebuild dispatch failed; the scheduled rebuild will pick up this entry.")
    parts.append(f"_mode: {mode} · sha: {checked_sha}_")
    body = "\n\n".join(parts)
    if len(body) > MAX_COMMENT_CHARS:
        body = body[: MAX_COMMENT_CHARS - 20] + "\n\n...(truncated)"
    return body


# ---------------------------------------------------------------- subcommands


def run_preflight(api: GitHubAPI, pr_number: int, comment_id: int) -> bool:
    """Fast stdlib-only check on issue_comment before checking out or installing anything."""
    pr = api.get_pr(pr_number)
    if pr.get("state") != "open" or pr.get("draft"):
        return False
    head_sha = (pr.get("head") or {}).get("sha")
    if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha):
        return False
    comment = api.get_comment(comment_id)
    ok, _ = parse_approval_comment(comment, head_sha)
    return ok


def _stage_and_check_entry(
    repo_root: Path,
    classification: FileClassification,
    raw_blobs: dict[str, bytes],
) -> tuple[dict[str, Any] | None, list[str]]:
    """Run check-paper --verify-licence, check_path_leaks, and site export dry-run on staged main copy."""
    import yaml
    from a4b.normaliser import view_entry
    from a4b.paper_check_v02 import _NoAliasLoader
    from a4b.registry import Registry
    from a4b.site import claims_map, claims_map_input

    # Parse with _NoAliasLoader and check depth <= 12
    docs: dict[str, Any] = {}
    for name in ENTRY_FILES:
        stem = name[:-5]
        try:
            doc = yaml.load(raw_blobs[name].decode("utf-8"), Loader=_NoAliasLoader)
        except Exception as exc:
            return None, [f"{name}: YAML parse error ({type(exc).__name__}: {exc})"]
        if yaml_max_depth(doc) > MAX_YAML_DEPTH:
            return None, [f"{name}: YAML nesting depth exceeds {MAX_YAML_DEPTH}"]
        docs[stem] = doc

    paper_doc = docs["paper"]
    if not isinstance(paper_doc, dict):
        return None, ["paper.yaml: must be a YAML mapping"]

    # Create a temporary work area pointing at main's checkout with ONLY the 3 blobs written into the target folder.
    target_dir = repo_root / classification.folder
    backup_dir: Path | None = None
    with tempfile.TemporaryDirectory(prefix="a4b_stage_") as stage_tmp:
        try:
            if target_dir.exists():
                backup_dir = Path(stage_tmp) / "backup"
                shutil.copytree(target_dir, backup_dir)
                shutil.rmtree(target_dir)
            target_dir.mkdir(parents=True, exist_ok=True)
            written_paths: list[Path] = []
            for name in ENTRY_FILES:
                p = target_dir / name
                p.write_bytes(raw_blobs[name])
                written_paths.append(p)

            # 1. a4b check-paper --verify-licence --json (120s timeout, no text cache, no tokens)
            env = {k: v for k, v in os.environ.items() if k not in ("A4B_TEXT_CACHE", "GITHUB_TOKEN", "GH_TOKEN")}
            src_dir = repo_root / "src"
            if src_dir.is_dir():
                env["PYTHONPATH"] = str(src_dir)
            try:
                cp = subprocess.run(
                    [sys.executable, "-I", "-m", "a4b.cli", "check-paper", str(target_dir), "--verify-licence", "--json"],
                    capture_output=True,
                    text=True,
                    timeout=CHECK_PAPER_TIMEOUT_S,
                    env=env,
                    cwd=str(repo_root),
                )
            except subprocess.TimeoutExpired:
                return None, [f"check-paper timed out after {CHECK_PAPER_TIMEOUT_S}s"]

            try:
                cp_out = json.loads(cp.stdout) if cp.stdout.strip() else {}
            except ValueError:
                cp_out = {}

            if cp.returncode == 2 or cp_out.get("result") == "not checked":
                reason = cp_out.get("reason") or "Europe PMC could not be reached"
                return {"not_checked": True, "docs": docs}, [f"not checked: {reason}"]
            if cp.returncode != 0 or cp_out.get("result") != "passed":
                errs = [f"{e.get('kind', 'ERR')}: {e.get('message', '')}" for e in (cp_out.get("errors") or [])]
                return None, errs or [f"check-paper failed with exit code {cp.returncode}"]
            if cp_out.get("text_source") != "fetched":
                return None, [f"text_source must be 'fetched', got {cp_out.get('text_source')!r}"]
            if cp_out.get("identity") != "checked against the article's own identifiers":
                return None, [f"paper identity was not verified: {cp_out.get('identity')!r}"]
            if cp_out.get("licence") != "checked against Europe PMC":
                return None, [f"paper licence was not verified: {cp_out.get('licence')!r}"]

            # 2. scripts/check_path_leaks.py on the 3 files (no tokens in env)
            leak_script = repo_root / "scripts" / "check_path_leaks.py"
            lp = subprocess.run(
                [sys.executable, "-I", str(leak_script), "--json", "--fail-on-unlisted-skips", *(str(p) for p in written_paths)],
                capture_output=True,
                text=True,
                timeout=60,
                env=env,
                cwd=str(repo_root),
            )
            try:
                lp_out = json.loads(lp.stdout) if lp.stdout.strip() else {}
            except ValueError:
                lp_out = {}
            if lp.returncode != 0 or lp_out.get("scanned_count") != 3 or lp_out.get("skipped_count") != 0 or lp_out.get("hits"):
                return None, [
                    f"path leak guard failed (rc={lp.returncode}, scanned={lp_out.get('scanned_count')}, "
                    f"skipped={lp_out.get('skipped_count')}, hits={len(lp_out.get('hits') or [])})"
                ]

            # 3. Dry-run site export: view_entry + claims_map
            try:
                reg = Registry.load(repo_root)
                view_entry(target_dir, reg=reg, repo_root=repo_root)
                rows, years, left_out = claims_map_input(repo_root / "papers", reg)
                claims_map(rows, years, left_out, reg)
            except Exception as exc:
                return None, [f"site export dry-run failed ({type(exc).__name__}: {exc})"]

            return {"docs": docs, "check_paper": cp_out}, []
        finally:
            if target_dir.exists():
                shutil.rmtree(target_dir)
            if backup_dir is not None and backup_dir.exists():
                shutil.copytree(backup_dir, target_dir)


def run_check(
    api: GitHubAPI,
    repo_root: Path,
    pr_number: int,
    event: str,
    *,
    expected_sha: str | None = None,
    comment_id: int | None = None,
    remote_url: str | None = None,
    allow_local_remote: bool = False,
    owner_login: str | None = None,
    stage_runner: Any = None,
) -> dict[str, str] | None:
    """Run the full `gate` check. Returns validated output dict, or None if run should exit quietly."""
    pr = api.get_pr(pr_number)
    if pr.get("state") != "open" or pr.get("draft"):
        return None
    head_sha = (pr.get("head") or {}).get("sha")
    if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha):
        raise GateError(f"invalid PR head SHA: {head_sha!r}")
    if expected_sha and head_sha != expected_sha:
        return None

    def result(verdict: str, pmcid: str, reasons: list[str], mode: str = "entry", **extra: Any) -> dict[str, str]:
        summary = {"verdict": verdict, "mode": mode, "pmcid": pmcid, "reasons": reasons, **extra}
        return {
            "verdict": verdict,
            "checked_sha": head_sha,
            "pmcid": pmcid,
            "summary_b64": encode_summary(summary),
        }

    base_ref = (pr.get("base") or {}).get("ref")
    if base_ref != "main":
        return result("fail", "", [f"pull request base branch is {base_ref!r}, must be 'main'"])

    user = pr.get("user") or {}
    author_login = validate_login(user.get("login"))
    author_id = user.get("id")
    if not author_login or not isinstance(author_id, int) or _is_ghost_user(user):
        return result("fail", "", ["pull request author login or numeric id is invalid"])

    commits_err = _validate_commits_count(pr)
    if commits_err:
        return result("fail", "", [commits_err])

    approval_comment: dict[str, Any] | None = None
    if event == "issue_comment":
        if comment_id is None:
            return None
        approval_comment = api.get_comment(comment_id)
        ok, _ = parse_approval_comment(approval_comment, head_sha)
        if not ok:
            return None

    changed_files_count = int(pr.get("changed_files") or 0)
    files = api.list_pr_files(pr_number)
    cls = classify_pr_files(files, changed_files_count, repo_root)
    if cls.kind in ("tooling", "flag", "fail"):
        return result(cls.kind, cls.pmcid, cls.reasons, mode=cls.kind)

    owner = owner_login or api.repo.split("/", 1)[0]
    is_suggestion = False
    approved_by_comment = False
    original_contributor_id: int | None = None
    main_contributor: str | None = None

    if cls.kind == "edit":
        original_contributor_id = lookup_original_contributor_id(api, repo_root, cls.folder)
        main_paper_text = (repo_root / cls.folder / "paper.yaml").read_text(encoding="utf-8", errors="replace")
        main_contributor = _extract_paper_ids_yaml_safe(main_paper_text, f"{cls.folder}/paper.yaml").get("contributor")
        if original_contributor_id is None or author_id != original_contributor_id:
            is_suggestion = True
            if event == "issue_comment" and approval_comment is not None:
                c_user = approval_comment.get("user") or {}
                c_id = c_user.get("id")
                c_login = c_user.get("login")
                is_owner = (isinstance(c_login, str) and c_login == owner) or approval_comment.get("author_association") == "OWNER"
                is_orig = original_contributor_id is not None and not _is_ghost_user(c_user) and c_id == original_contributor_id
                if not (is_orig or is_owner):
                    return None
                approved_by_comment = True
        elif event == "issue_comment":
            # Own edit does not need approval comments; ignore random comments cleanly.
            return None
    elif event == "issue_comment":
        # New entry is never approved via issue_comment.
        return None

    clone_url = remote_url or f"https://github.com/{api.repo}.git"
    raw_blobs, fetch_problems = fetch_and_verify_blobs(
        clone_url, pr_number, head_sha, cls, repo_root, allow_local_remote=allow_local_remote,
    )
    if fetch_problems or raw_blobs is None:
        return result("fail", cls.pmcid, fetch_problems, mode=cls.kind)

    byte_problems: list[str] = []
    for name in ENTRY_FILES:
        byte_problems.extend(scan_raw_bytes(name, raw_blobs[name]))
    if byte_problems:
        return result("fail", cls.pmcid, byte_problems, mode=cls.kind)

    paper_text = raw_blobs["paper.yaml"].decode("utf-8")
    line_problems = check_paper_yaml_line_lengths(paper_text)
    if line_problems:
        return result("fail", cls.pmcid, line_problems, mode=cls.kind)

    if cls.kind == "new":
        head_ids = extract_paper_ids_regex(paper_text)
        dup_problems = find_duplicate_ids_on_main(
            repo_root, cls.pmcid, head_ids.get("pmid"), head_ids.get("doi"), use_yaml=True,
        )
        if dup_problems:
            return result("fail", cls.pmcid, dup_problems, mode=cls.kind)

    runner = stage_runner or _stage_and_check_entry
    stage_out, stage_problems = runner(repo_root, cls, raw_blobs)
    if stage_problems:
        not_checked = bool(stage_out and stage_out.get("not_checked"))
        return result("fail", cls.pmcid, stage_problems, mode=cls.kind, not_checked=not_checked)

    docs = (stage_out or {}).get("docs") or {}
    paper_doc = docs.get("paper") or {}

    if cls.kind == "new":
        parsed_pmid = str(paper_doc.get("pmid")) if paper_doc.get("pmid") is not None else None
        parsed_doi = str(paper_doc.get("doi")) if paper_doc.get("doi") is not None else None
        parsed_dups = find_duplicate_ids_on_main(
            repo_root, cls.pmcid, parsed_pmid, parsed_doi, use_yaml=True,
        )
        if parsed_dups:
            return result("fail", cls.pmcid, parsed_dups, mode=cls.kind)

    # Format 0.2, identifiers, provenance, contributor, access_status rules
    meta_problems: list[str] = []
    if paper_doc.get("schema_version") != "0.2":
        meta_problems.append(f"schema_version must be '0.2', got {paper_doc.get('schema_version')!r}")
    if paper_doc.get("paper_id") != cls.pmcid or paper_doc.get("pmcid") != cls.pmcid:
        meta_problems.append(f"paper_id and pmcid must both equal {cls.pmcid!r}")
    if paper_doc.get("access_status") not in ALLOWED_ACCESS_STATUSES:
        meta_problems.append(f"access_status must be one of {list(ALLOWED_ACCESS_STATUSES)}")
    prov = paper_doc.get("provenance")
    if not isinstance(prov, dict):
        meta_problems.append("paper.yaml must contain a provenance mapping")
        contributor = None
    else:
        contributor = prov.get("contributor")
        if not isinstance(contributor, str) or not contributor or contributor == "demo_seed":
            meta_problems.append("provenance.contributor must be a valid GitHub login and not 'demo_seed'")
    if contributor is not None:
        if is_suggestion:
            if contributor != main_contributor:
                meta_problems.append(
                    f"suggestion must leave provenance.contributor unchanged ({main_contributor!r}), got {contributor!r}"
                )
        else:
            if contributor != author_login:
                meta_problems.append(
                    f"provenance.contributor {contributor!r} must equal pull request author {author_login!r}"
                )
    if meta_problems:
        return result("fail", cls.pmcid, meta_problems, mode="suggestion" if is_suggestion else cls.kind)

    # Soft limits & body rules -> flag
    flag_reasons = check_soft_limits(raw_blobs, docs) + check_body_rules(pr.get("body"), cls.pmcid)
    mode = "suggestion" if is_suggestion else cls.kind
    if flag_reasons:
        return result("flag", cls.pmcid, flag_reasons, mode=mode)
    if is_suggestion and not approved_by_comment:
        return result("suggest", cls.pmcid, ["passed all checks; awaiting contributor or owner approval"], mode="suggestion")
    return result("merge", cls.pmcid, [], mode=mode)


def refresh_main_checkout(repo_root: Path, remote_url: str, *, allow_local_remote: bool = False) -> None:
    """Fetch fresh refs/heads/main and detach repo_root to it before merge-time checks."""
    cmd = []
    if not allow_local_remote:
        cmd += ["-c", "protocol.file.allow=never"]
    cmd += ["fetch", "--no-tags", "--no-recurse-submodules", remote_url, "refs/heads/main"]
    proc = _git(repo_root, *cmd, check=False, no_lazy_fetch=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise GateError(f"failed to refresh main checkout: {err[:300]}")
    co = _git(repo_root, "checkout", "--detach", "-q", "FETCH_HEAD", check=False)
    if co.returncode != 0:
        err = co.stderr.decode("utf-8", errors="replace").strip()
        raise GateError(f"failed to detach main checkout: {err[:300]}")


def run_merge(
    api: GitHubAPI,
    repo_root: Path,
    pr_number: int,
    checked_sha: str,
    event: str,
    *,
    comment_id: int | None = None,
    remote_url: str | None = None,
    allow_local_remote: bool = False,
    owner_login: str | None = None,
    refresh_main: bool = False,
) -> dict[str, str]:
    """Stdlib + git only merge job: re-verifies PR, tree modes, main state, ownership, approval, then merges."""
    validate_sha(checked_sha)
    clone_url = remote_url or f"https://github.com/{api.repo}.git"
    if refresh_main:
        refresh_main_checkout(repo_root, clone_url, allow_local_remote=allow_local_remote)
    pr = api.get_pr(pr_number)
    if pr.get("state") != "open":
        raise GateError(f"PR #{pr_number} is not open (state={pr.get('state')!r})")
    if pr.get("draft"):
        raise GateError(f"PR #{pr_number} is a draft")
    if (pr.get("base") or {}).get("ref") != "main":
        raise GateError(f"PR #{pr_number} base branch is not main")
    head_sha = (pr.get("head") or {}).get("sha")
    if head_sha != checked_sha:
        raise GateError(f"PR #{pr_number} head SHA changed ({head_sha} != {checked_sha})")

    user = pr.get("user") or {}
    author_login = validate_login(user.get("login"))
    author_id = user.get("id")
    if not author_login or not isinstance(author_id, int) or _is_ghost_user(user):
        raise GateError("PR author login or numeric id is invalid")

    commits_err = _validate_commits_count(pr)
    if commits_err:
        raise GateError(f"PR #{pr_number}: {commits_err}")

    changed_files_count = int(pr.get("changed_files") or 0)
    files = api.list_pr_files(pr_number)
    cls = classify_pr_files(files, changed_files_count, repo_root)
    if cls.kind not in ("new", "edit"):
        raise GateError(f"merge refused: classification is {cls.kind!r} ({'; '.join(cls.reasons)})")

    body_problems = check_body_rules(pr.get("body"), cls.pmcid)
    if body_problems:
        raise GateError(f"merge refused: body rules failed ({'; '.join(body_problems)})")

    clone_url = remote_url or f"https://github.com/{api.repo}.git"
    raw_blobs, fetch_problems = fetch_and_verify_blobs(
        clone_url, pr_number, checked_sha, cls, repo_root, allow_local_remote=allow_local_remote,
    )
    if fetch_problems or raw_blobs is None:
        raise GateError(f"merge refused: blob verification failed ({'; '.join(fetch_problems)})")

    paper_text = raw_blobs["paper.yaml"].decode("utf-8", errors="replace")
    line_problems = check_paper_yaml_line_lengths(paper_text)
    if line_problems:
        raise GateError(f"merge refused: {'; '.join(line_problems)}")

    head_ids = extract_paper_ids_regex(paper_text)
    if cls.kind == "new":
        dup_problems = find_duplicate_ids_on_main(repo_root, cls.pmcid, head_ids.get("pmid"), head_ids.get("doi"))
        if dup_problems:
            raise GateError(f"merge refused: duplicate on fresh main ({'; '.join(dup_problems)})")
        if head_ids.get("contributor") != author_login:
            raise GateError("merge refused: provenance.contributor does not match PR author")
        title = f"Add paper {cls.pmcid} (#{pr_number})"
        message = f"Automated trusted paper gate merge for {cls.pmcid} (PR #{pr_number})."
    else:
        owner = owner_login or api.repo.split("/", 1)[0]
        original_contributor_id = lookup_original_contributor_id(api, repo_root, cls.folder)
        main_paper_text = (repo_root / cls.folder / "paper.yaml").read_text(encoding="utf-8", errors="replace")
        main_contributor = extract_paper_ids_regex(main_paper_text).get("contributor")
        is_own_edit = original_contributor_id is not None and author_id == original_contributor_id
        if is_own_edit:
            if head_ids.get("contributor") != author_login:
                raise GateError("merge refused: own edit contributor does not match PR author")
            title = f"Update paper {cls.pmcid} (#{pr_number})"
            message = f"Automated trusted paper gate update for {cls.pmcid} (PR #{pr_number})."
        else:
            if head_ids.get("contributor") != main_contributor:
                raise GateError("merge refused: suggestion altered provenance.contributor")
            if event != "issue_comment" or comment_id is None:
                raise GateError("merge refused: suggestion has no approval comment")
            comment = api.get_comment(comment_id)
            ok, why = parse_approval_comment(comment, checked_sha)
            if not ok:
                raise GateError(f"merge refused: approval comment invalid ({why})")
            c_user = comment.get("user") or {}
            c_id = c_user.get("id")
            c_login = c_user.get("login")
            is_owner = (isinstance(c_login, str) and c_login == owner) or comment.get("author_association") == "OWNER"
            is_orig = original_contributor_id is not None and not _is_ghost_user(c_user) and c_id == original_contributor_id
            if not (is_orig or is_owner):
                raise GateError("merge refused: approval commenter is neither original contributor nor owner")
            title = f"Update paper {cls.pmcid} (approved suggestion, #{pr_number})"
            message = f"Automated trusted paper gate merge of approved suggestion for {cls.pmcid} (PR #{pr_number})."

    pre_merge_main_sha = _git(repo_root, "rev-parse", "HEAD").stdout.decode("ascii").strip()
    merge_resp = api.merge_pr(pr_number, checked_sha, title, message)
    merge_sha = merge_resp.get("sha")
    if not isinstance(merge_sha, str) or not SHA_RE.fullmatch(merge_sha):
        msg = f"PR #{pr_number} WAS MERGED, but post-merge diff check failed: merge response missing valid sha ({merge_sha!r})"
        print(f"::error::{msg}", file=sys.stderr)
        raise GateError(msg)
    merge_commit: dict[str, Any] | None = None
    last_commit_err: GateError | None = None
    for attempt in range(2):
        try:
            merge_commit = api.get_commit(merge_sha)
            break
        except GateError as exc:
            last_commit_err = exc
            if attempt == 0:
                time.sleep(0.5)
    if merge_commit is None:
        msg = (
            f"PR #{pr_number} WAS MERGED ({merge_sha}), but post-merge diff check failed: "
            f"could not fetch merge commit ({last_commit_err})"
        )
        print(f"::error::{msg}", file=sys.stderr)
        raise GateError(msg)
    commit_files = merge_commit.get("files")
    if not isinstance(commit_files, list) or not commit_files:
        msg = f"PR #{pr_number} WAS MERGED ({merge_sha}), but post-merge diff check failed: merge commit reported no files"
        print(f"::error::{msg}", file=sys.stderr)
        raise GateError(msg)
    allowed_folder_paths = {f"{cls.folder}/{name}" for name in ENTRY_FILES}
    touched: list[str] = []
    for f in commit_files:
        if not isinstance(f, dict):
            continue
        fname = str(f.get("filename") or "")
        if fname:
            touched.append(fname)
        prev = f.get("previous_filename")
        if isinstance(prev, str) and prev:
            touched.append(prev)
    outside = [p for p in touched if p not in allowed_folder_paths]
    if not touched or outside:
        msg = (
            f"PR #{pr_number} WAS MERGED ({merge_sha}), but post-merge diff check failed: "
            f"touched disallowed path(s) {', '.join(outside[:5]) or 'none'}"
        )
        print(f"::error::{msg}", file=sys.stderr)
        raise GateError(msg)
    parents = [
        p.get("sha")
        for p in (merge_commit.get("parents") or [])
        if isinstance(p, dict) and isinstance(p.get("sha"), str)
    ]
    if parents and parents != [pre_merge_main_sha]:
        print(
            f"::warning::main moved between refresh ({pre_merge_main_sha[:12]}) and merge "
            f"({merge_sha[:12]}, parent={parents[0][:12]}); post-merge diff verified only {cls.folder} was touched.",
            file=sys.stderr,
        )

    dispatched = "false"
    try:
        api.dispatch_pages("main")
        dispatched = "true"
    except GateError as exc:
        dispatched = "false"
        print(
            f"::warning::Pages workflow dispatch failed after merge (scheduled rebuild will recover): {exc}",
            file=sys.stderr,
        )
    return {"merged": "true", "pages_dispatched": dispatched}


def run_report(
    api: GitHubAPI,
    pr_number: int,
    verdict: str,
    checked_sha: str,
    pmcid: str,
    summary_b64: str,
    *,
    merge_result: str = "",
    pages_dispatched: str = "",
) -> None:
    """Update labels and sticky comment for the checked head SHA."""
    validate_output_token("verdict", verdict)
    validate_sha(checked_sha)
    if pmcid:
        validate_pmcid(pmcid)
    if verdict == "tooling":
        return

    pr = api.get_pr(pr_number)
    current_head = (pr.get("head") or {}).get("sha")
    if pr.get("state") == "open" and current_head != checked_sha:
        return

    summary = decode_summary(summary_b64)
    effective_verdict = verdict
    pr_is_merged = bool(pr.get("merged") or pr.get("merged_at"))
    if verdict == "merge":
        if merge_result == "success":
            summary["merged"] = True
            if pages_dispatched == "false":
                summary["pages_dispatch_failed"] = True
        elif merge_result and merge_result != "skipped":
            if pr_is_merged:
                summary["merged"] = True
                summary["post_merge_failed"] = True
                summary.setdefault("reasons", []).append(
                    f"pull request was merged, but the post-merge check failed (result={merge_result})"
                )
            else:
                effective_verdict = "fail"
                summary.setdefault("reasons", []).append(f"merge job did not succeed (result={merge_result})")

    desired_label: str | None = {
        "merge": "checked",
        "suggest": "suggestion",
        "flag": "needs-owner",
        "fail": None,
    }[effective_verdict]

    existing_labels = set(api.list_issue_labels(pr_number))
    for lb in GATE_LABELS:
        if lb in existing_labels and lb != desired_label:
            api.remove_label(pr_number, lb)
    if desired_label and desired_label not in existing_labels:
        api.add_labels(pr_number, [desired_label])

    comment_body = render_sticky_comment(effective_verdict, pmcid, checked_sha, summary)
    existing_comments = api.list_issue_comments(pr_number)
    sticky = next(
        (
            c for c in existing_comments
            if isinstance(c.get("user"), dict)
            and c["user"].get("type") == "Bot"
            and c["user"].get("login") == "github-actions[bot]"
            and isinstance(c.get("body"), str)
            and STICKY_MARKER in c["body"]
        ),
        None,
    )
    if sticky and isinstance(sticky.get("id"), int):
        api.update_comment(sticky["id"], comment_body)
    else:
        api.create_comment(pr_number, comment_body)


# ---------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ci_paper_gate.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pre = sub.add_parser("preflight")
    p_pre.add_argument("--repo", required=True)
    p_pre.add_argument("--pr", required=True)
    p_pre.add_argument("--comment-id", required=True)
    p_pre.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))

    p_chk = sub.add_parser("check")
    p_chk.add_argument("--repo", required=True)
    p_chk.add_argument("--pr", required=True)
    p_chk.add_argument("--event", required=True, choices=("pull_request_target", "issue_comment", "workflow_dispatch"))
    p_chk.add_argument("--expected-sha", default=None)
    p_chk.add_argument("--comment-id", default=None)
    p_chk.add_argument("--repo-root", type=Path, default=Path("."))
    p_chk.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))

    p_mrg = sub.add_parser("merge")
    p_mrg.add_argument("--repo", required=True)
    p_mrg.add_argument("--pr", required=True)
    p_mrg.add_argument("--checked-sha", required=True)
    p_mrg.add_argument("--event", required=True, choices=("pull_request_target", "issue_comment", "workflow_dispatch"))
    p_mrg.add_argument("--comment-id", default=None)
    p_mrg.add_argument("--repo-root", type=Path, default=Path("."))
    p_mrg.add_argument("--refresh-main", action="store_true")
    p_mrg.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))

    p_rep = sub.add_parser("report")
    p_rep.add_argument("--repo", required=True)
    p_rep.add_argument("--pr", required=True)
    p_rep.add_argument("--verdict", required=True)
    p_rep.add_argument("--checked-sha", required=True)
    p_rep.add_argument("--pmcid", default="")
    p_rep.add_argument("--summary-b64", required=True)
    p_rep.add_argument("--merge-result", default="")
    p_rep.add_argument("--pages-dispatched", default="")

    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN")
    api = GitHubAPI(args.repo, token=token)
    pr_num = validate_positive_int(args.pr, "pr")

    if args.cmd == "preflight":
        cid = validate_positive_int(args.comment_id, "comment_id")
        ok = run_preflight(api, pr_num, cid)
        write_github_output(args.github_output, {"proceed": "true" if ok else "false"})
        return 0

    if args.cmd == "check":
        exp_sha = validate_sha(args.expected_sha) if args.expected_sha else None
        cid = validate_positive_int(args.comment_id, "comment_id") if args.comment_id else None
        out = run_check(api, args.repo_root.resolve(), pr_num, args.event, expected_sha=exp_sha, comment_id=cid)
        if out is None:
            return 0
        write_github_output(args.github_output, out)
        return 1 if out["verdict"] == "fail" else 0

    if args.cmd == "merge":
        cid = validate_positive_int(args.comment_id, "comment_id") if args.comment_id else None
        out = run_merge(
            api, args.repo_root.resolve(), pr_num, args.checked_sha, args.event,
            comment_id=cid, refresh_main=args.refresh_main,
        )
        write_github_output(args.github_output, out)
        return 0

    if args.cmd == "report":
        run_report(
            api,
            pr_num,
            args.verdict,
            args.checked_sha,
            args.pmcid,
            args.summary_b64,
            merge_result=args.merge_result,
            pages_dispatched=args.pages_dispatched,
        )
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
