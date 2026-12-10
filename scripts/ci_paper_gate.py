#!/usr/bin/env python3
"""Trusted paper gate for Agents for Biology (KAN-187).

Subcommands:
  preflight  Stdlib-only early filter for issue_comment approval events.
  pushbound  Stdlib-only per-account bound on pull_request_target runs, before the gate job starts.
  check      Full trusted paper check (runs in `gate` job on code from main).
  merge      Stdlib + git only re-verification, squash merge, and Pages dispatch.
  report     Stdlib-only label update and hardened sticky comment.
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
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
MAX_DATA_YAML_BYTES = 262_144
MAX_REPRO_YAML_BYTES = 4_096
MAX_REPRODUCTION_FILES = 3
MAX_REVIEW_YAML_BYTES = 32_768
REVIEW_SLOTS = 2
REVIEW_MAX_FILES = 20
REVIEW_MAX_AMENDMENTS = 2
MAX_PAPER_YAML_LINE_CHARS = 1_000
MAX_PR_BODY_CHARS = 65_536
MAX_YAML_DEPTH = 12
MAX_INT_TEXT = 64
MAX_PR_FILES = 3_000
MAX_PR_COMMITS = 50
MERGE_VERIFY_ATTEMPTS = 3
MERGE_BASE_MODIFIED_ATTEMPTS = 4
MERGE_BASE_MODIFIED_BACKOFF_S = 2.0
MERGE_BASE_MODIFIED_TEXT = "Base branch was modified"
MERGE_RETRY_DEADLINE_S = 150
MAX_CONCURRENT_GATES_PER_AUTHOR = 2
PUSH_RUNS_PER_PAGE = 100
GATE_CONCURRENCY_WINDOW_MINUTES = 40
ACTIVE_RUN_STATUSES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})
DATA_AUTO_MERGE = True
REPRODUCTION_AUTO_MERGE = True
REVIEW_AUTO_MERGE = True
DATA_RECEIPT_CAP_PER_DAY = 5
DATA_RECEIPT_WINDOW_HOURS = 24
MAX_RECEIPTS_SCANNED = 500
SITE_EXPORT_TIMEOUT_S = 180
COMMENT_TRIGGER_MAX_PER_ACTOR_PER_HOUR = 15
PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR = 60
TRIGGER_RATE_WINDOW_HOURS = 1
MAX_SUMMARY_B64_BYTES = 32_768
MAX_COMMENT_CHARS = 60_000
MAX_MERGE_DETAIL_CHARS = 500
CHECK_PAPER_TIMEOUT_S = 420
GIT_TIMEOUT_S = 60
API_TIMEOUT_S = 30
GHOST_USER_ID = 10137
GHOST_USER_LOGIN = "ghost"
GITHUB_ACTIONS_BOT_ID = 41898282
GITHUB_ACTIONS_BOT_LOGIN = "github-actions[bot]"

ENTRY_FILES = ("paper.yaml", "experiments.yaml", "claims.yaml")
ALLOWED_ACCESS_STATUSES = ("open_access_reuse", "free_to_read_no_reuse")
VALID_VERDICTS = ("merge", "suggest", "flag", "tooling", "fail")
GATE_LABELS = ("checked", "suggestion", "needs-owner")
STICKY_MARKER = "<!-- a4b-paper-gate -->"
MERGE_STATUS_403 = "behind_main_403"
MERGE_STATUS_DUP = "duplicate_ids_post_merge"
RETRY_STATUSES = frozenset({"merge_cancelled", "merge_failed", "not_checked"})

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_RUN_PR_RE = re.compile(
    r"^Paper gate #([1-9][0-9]*)(?: @?[0-9a-f]{12,40}(?: [0-9a-f]{12}(?: (?:id-[0-9]{1,20}|login-[a-z0-9-]{1,39}|none))?)?)?$"
)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
BODY_HASH_RE = re.compile(r"^[0-9a-f]{12}$")
PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$")
LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
LOGIN_LOWER_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?$")
B64_RE = re.compile(r"^[A-Za-z0-9+/=]*$")
PAPER_PATH_RE = re.compile(r"^papers/([^/]+)/(PMC[0-9]{1,12})/(paper|experiments|claims)\.yaml$")
DATA_PATH_RE = re.compile(r"^papers/([^/]+)/(PMC[0-9]{1,12})/data\.yaml$")
REPRO_PATH_RE = re.compile(r"^papers/([^/]+)/(PMC[0-9]{1,12})/reproductions/([a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?)\.yaml$")
REPRO_REL_RE = re.compile(r"^reproductions/([a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?)\.yaml$")
REVIEW_PATH_RE = re.compile(r"^papers/([^/]+)/(PMC[0-9]{1,12})/reviews/([a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?)\.yaml$")
REVIEW_REL_RE = re.compile(r"^reviews/([a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?)\.yaml$")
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


class GitHubHTTPError(GateError):
    """HTTP error returned by the GitHub REST API, preserving status code."""

    def __init__(self, status_code: int, message: str, *, rate_limited: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.rate_limited = rate_limited


def compute_body_hash(body: str | None) -> str:
    """Return a 12-hex SHA-256 digest of the pull request description."""
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()[:12]


@dataclass
class FileClassification:
    kind: str  # "new" | "edit" | "new_with_data" | "data_add" | "data_edit" | "reproduction_add" | "review_add" | "review_amend" | "tooling" | "flag" | "fail"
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


def validate_nonneg_int(raw: Any, label: str) -> int:
    if isinstance(raw, bool):
        raise GateError(f"{label} must be a non-negative integer")
    text = str(raw).strip()
    if not text.isascii() or not text.isdigit() or len(text) > 9:
        raise GateError(f"{label} must be a non-negative integer, got {raw!r}")
    return int(text)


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


def _sanitize_merge_detail(text: str) -> str:
    """Scrub control characters, newlines, and heredoc markers for GITHUB_OUTPUT and sticky reporting."""
    cleaned = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in text)
    while "<<" in cleaned:
        cleaned = cleaned.replace("<<", "< <")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > MAX_MERGE_DETAIL_CHARS:
        cleaned = cleaned[: MAX_MERGE_DETAIL_CHARS - 3].rstrip() + "..."
    return cleaned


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
    elif key == "claims_hash":
        if value != "" and not CHECKED_CLAIMS_RE.fullmatch(value):
            raise GateError(f"invalid claims_hash token: {value!r}")
    elif key == "summary_b64":
        if len(value) > MAX_SUMMARY_B64_BYTES or not B64_RE.fullmatch(value):
            raise GateError("invalid summary_b64 output token")
    elif key in ("proceed", "skip_queue", "merged", "pages_dispatched"):
        if value not in ("true", "false"):
            raise GateError(f"invalid boolean token for {key!r}: {value!r}")
    elif key == "merge_status":
        if value not in ("merged", MERGE_STATUS_403, MERGE_STATUS_DUP):
            raise GateError(f"invalid merge_status token: {value!r}")
    elif key == "merge_detail":
        if len(value) > MAX_MERGE_DETAIL_CHARS or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise GateError(f"invalid merge_detail token: {value!r}")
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
            "User-Agent": "Python-urllib/3",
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
                raise GitHubHTTPError(
                    exc.code,
                    f"GitHub API rate limit exceeded on {method} {path}: {exc.code}",
                    rate_limited=True,
                ) from exc
            raise GitHubHTTPError(
                exc.code,
                f"GitHub API {method} {path} failed with HTTP {exc.code}: {err_body[:400]}",
            ) from exc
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

    def dispatch_trusted_verifications(self, ref: str = "main", inputs: dict[str, Any] | None = None) -> None:
        body: dict[str, Any] = {"ref": ref}
        if inputs:
            body["inputs"] = inputs
        self.request(
            "POST",
            f"/repos/{self.repo}/actions/workflows/trusted_verifications.yml/dispatches",
            body,
        )

    def dispatch_sweep(self, ref: str = "main") -> None:
        self.request("POST", f"/repos/{self.repo}/actions/workflows/paper_gate_sweep.yml/dispatches", {"ref": ref})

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

    def list_issue_comments(self, pr_number: int, total: int | None = None) -> list[dict[str, Any]]:
        """Page 1 (oldest 100) plus the last page when `total` (the PR's comment count) says there is one.

        Cost is at most two calls whatever the comment count; a comment on neither page is not seen."""
        base = f"/repos/{self.repo}/issues/{pr_number}/comments?per_page=100&page="
        _, first = self.request("GET", base + "1")
        if not isinstance(first, list):
            return []
        if len(first) < 100 or not isinstance(total, int) or isinstance(total, bool):
            return first
        last_page = -(-total // 100)
        if last_page < 2:
            return first
        _, last = self.request("GET", base + str(last_page))
        seen = {c.get("id") for c in first if isinstance(c, dict)}
        return first + [c for c in (last if isinstance(last, list) else []) if isinstance(c, dict) and c.get("id") not in seen]

    def create_comment(self, pr_number: int, body: str) -> dict[str, Any]:
        _, data = self.request("POST", f"/repos/{self.repo}/issues/{pr_number}/comments", {"body": body})
        return data if isinstance(data, dict) else {}

    def update_comment(self, comment_id: int, body: str) -> dict[str, Any]:
        _, data = self.request("PATCH", f"/repos/{self.repo}/issues/comments/{comment_id}", {"body": body})
        return data if isinstance(data, dict) else {}

    def list_recent_workflow_runs(
        self,
        *,
        actor: str,
        event: str,
        since_iso: str,
        per_page: int = PUSH_RUNS_PER_PAGE,
    ) -> list[dict[str, Any]]:
        actor_login = validate_login(actor)
        if not actor_login:
            raise GateError(f"invalid workflow run actor: {actor!r}")
        if event not in ("issue_comment", "pull_request_target"):
            raise GateError(f"unsupported rate-limit event filter: {event!r}")
        query = (
            f"actor={urllib.parse.quote(actor_login, safe='')}"
            f"&event={urllib.parse.quote(event, safe='')}"
            f"&created={urllib.parse.quote('>=' + since_iso, safe='')}"
            f"&per_page={per_page}"
        )
        _, data = self.request("GET", f"/repos/{self.repo}/actions/workflows/paper_gate.yml/runs?{query}")
        if not isinstance(data, dict) or not isinstance(data.get("workflow_runs"), list):
            raise GateError("unexpected workflow runs response")
        return [r for r in data["workflow_runs"] if isinstance(r, dict)]

    def list_recent_dispatch_runs(self, *, since_iso: str, per_page: int = PUSH_RUNS_PER_PAGE) -> list[dict[str, Any]]:
        query = f"event=workflow_dispatch&created={urllib.parse.quote('>=' + since_iso, safe='')}&per_page={per_page}"
        _, data = self.request("GET", f"/repos/{self.repo}/actions/workflows/paper_gate.yml/runs?{query}")
        if not isinstance(data, dict) or not isinstance(data.get("workflow_runs"), list):
            raise GateError("unexpected workflow runs response")
        return [r for r in data["workflow_runs"] if isinstance(r, dict)]

    def list_recent_closed_prs(self, per_page: int = 100) -> list[dict[str, Any]]:
        _, data = self.request(
            "GET",
            f"/repos/{self.repo}/pulls?state=closed&sort=updated&direction=desc&per_page={per_page}",
        )
        if not isinstance(data, list):
            raise GateError("unexpected closed pull requests response")
        return [p for p in data if isinstance(p, dict)]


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
    if isinstance(obj, (list, tuple, set, frozenset)):
        if not obj:
            return current + 1
        return max(yaml_max_depth(v, current + 1) for v in obj)
    return current


def _match_entry_path(path: str) -> tuple[str, str, str] | None:
    """Match a PR path against core entry files, data.yaml, reproductions/<login>.yaml or reviews/<login>.yaml."""
    if m := PAPER_PATH_RE.fullmatch(path):
        return m.group(1), m.group(2), f"{m.group(3)}.yaml"
    if m := DATA_PATH_RE.fullmatch(path):
        return m.group(1), m.group(2), "data.yaml"
    if m := REPRO_PATH_RE.fullmatch(path):
        return m.group(1), m.group(2), f"reproductions/{m.group(3)}.yaml"
    if m := REVIEW_PATH_RE.fullmatch(path):
        return m.group(1), m.group(2), f"reviews/{m.group(3)}.yaml"
    return None


def _canonical_yaml_value(obj: Any) -> str:
    """Deterministic text of a parsed YAML value, kept equal to a4b.claims_hash._canonical (a test compares them)."""
    import datetime

    if obj is None:
        return "n"
    if isinstance(obj, bool):
        return f"b{int(obj)}"
    if isinstance(obj, int):
        return f"i{obj:x}"
    if isinstance(obj, float):
        return f"f{obj!r}"
    if isinstance(obj, str):
        return "s" + json.dumps(obj, ensure_ascii=True)
    if isinstance(obj, (datetime.datetime, datetime.date)):
        return f"t{type(obj).__name__}:{obj.isoformat()}"
    if isinstance(obj, bytes):
        return "x" + obj.hex()
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(_canonical_yaml_value(v) for v in obj) + "]"
    if isinstance(obj, (set, frozenset)):
        return "<" + ",".join(sorted(_canonical_yaml_value(v) for v in obj)) + ">"
    if isinstance(obj, dict):
        return "{" + ",".join(sorted(f"{_canonical_yaml_value(k)}:{_canonical_yaml_value(v)}" for k, v in obj.items())) + "}"
    raise GateError(f"cannot canonicalise a {type(obj).__name__}")


def _claims_sort_key(entry: Any) -> tuple[str, str]:
    """The canonical text of an entry's claim_id, then of the whole entry. An entry that is not a mapping or has no
    claim_id sorts after the rest. Text compares with text, so the sort never mixes types."""
    cid = _canonical_yaml_value(entry["claim_id"]) if isinstance(entry, dict) and "claim_id" in entry else "~"
    return cid, _canonical_yaml_value(entry)


def _claims_sorted(doc: Any) -> Any:
    """`doc` with its top-level `claims` list in claim_id order, so reordering the claims is not a content change. A
    document whose `claims` is missing or not a list is left as it is. Any list gets an order, and a missing, non-string
    or repeated claim_id, or an entry that is not a mapping, never raises."""
    if not isinstance(doc, dict) or not isinstance(doc.get("claims"), list):
        return doc
    return {**doc, "claims": sorted(doc["claims"], key=_claims_sort_key)}


def claims_content_sha256(raw: bytes) -> str:
    """sha256 of the canonical form of a parsed claims.yaml: comments, whitespace, quoting, mapping key order and the
    order of the top-level claims do not change it, and the order of every other list does. Equal to
    a4b.claims_hash.claims_content_sha256. Raises GateError when the bytes do not parse,
    or when PyYAML is not installed (the merge job installs nothing and gets the hash from the check job)."""
    try:
        import yaml
    except ImportError as exc:
        raise GateError("PyYAML is required to hash the content of claims.yaml") from exc

    class _Bounded(yaml.SafeLoader):
        """Refuses aliases, nesting deeper than MAX_YAML_DEPTH and int text longer than MAX_INT_TEXT, as
        a4b.yaml_bounds.BoundedSafeLoader does."""

        def __init__(self, stream: Any) -> None:
            super().__init__(stream)
            self._bounded_depth = 0

        def compose_node(self, parent: Any, index: Any) -> Any:
            if self.check_event(yaml.AliasEvent):
                raise GateError("claims.yaml uses a YAML alias")
            nested = self.check_event(yaml.SequenceStartEvent, yaml.MappingStartEvent)
            if nested:
                self._bounded_depth += 1
                if self._bounded_depth > MAX_YAML_DEPTH:
                    raise GateError(f"YAML nesting depth exceeds {MAX_YAML_DEPTH}")
            try:
                node = super().compose_node(parent, index)
            finally:
                if nested:
                    self._bounded_depth -= 1
            if isinstance(node, yaml.ScalarNode) and node.tag == "tag:yaml.org,2002:int" and len(node.value) > MAX_INT_TEXT:
                raise GateError(f"integer longer than {MAX_INT_TEXT} characters")
            return node

    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=_Bounded)
        return hashlib.sha256(_canonical_yaml_value(_claims_sorted(doc)).encode("utf-8")).hexdigest()
    except GateError:
        raise
    except Exception as exc:
        raise GateError(f"claims.yaml cannot be parsed for its content hash: {type(exc).__name__}: {exc}") from exc


_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
CHECKED_CLAIMS_RE = re.compile(r"^([0-9a-f]{64}):([0-9a-f]{64})$")
_CONTENT_SHA_HINTS: dict[str, str] = {}


def set_checked_claims(value: str | None) -> None:
    """Give the merge job the content hash the check job computed for main's claims.yaml, as `<sha256 of the bytes>:<content
    hash>`. The merge job installs nothing, so it may have no PyYAML. A hint applies only to bytes with that sha256."""
    _CONTENT_SHA_HINTS.clear()
    if value:
        m = CHECKED_CLAIMS_RE.fullmatch(value)
        if not m:
            raise GateError(f"invalid checked claims hash: {value!r}")
        _CONTENT_SHA_HINTS[m.group(1)] = m.group(2)


def _main_content_sha(claims_raw: bytes) -> str:
    """The content hash of claims bytes: the checked hint for these exact bytes if the merge job was given one, else computed."""
    hint = _CONTENT_SHA_HINTS.get(hashlib.sha256(claims_raw).hexdigest())
    return hint if hint is not None else claims_content_sha256(claims_raw)


def _claims_hash_problem(raw: bytes) -> str | None:
    """A refusal reason when claims.yaml cannot be content-hashed. A claims.yaml that cannot be hashed would hold every
    review slot of its paper for good, so it is refused at add and at edit."""
    try:
        claims_content_sha256(raw)
    except GateError as exc:
        return f"claims.yaml: its content cannot be hashed for review freshness, so it is refused ({exc})"
    return None


def _review_text_is_fresh(raw_text: str, raw_sha: str, content_sha: str) -> bool:
    """Whether a review file counts toward the slots. A review carrying `claims_content_sha256` is stale only when that
    is a 64-hex string that differs from the content hash of main's claims.yaml. One without the key is compared on
    `claims_sha256` against the raw hash. A value that is not a readable string never frees a slot."""
    if any(line.startswith("claims_content_sha256:") for line in raw_text.split("\n")):
        got = _top_level_scalar(raw_text, "claims_content_sha256")
        return not (isinstance(got, str) and _HEX64_RE.match(got) and got != content_sha)
    got = _top_level_scalar(raw_text, "claims_sha256")
    return got == raw_sha or not (isinstance(got, str) and _HEX64_RE.match(got))


def _fresh_review_count(folder_dir: Path) -> int:
    """Review files on main that count toward REVIEW_SLOTS (see `_review_text_is_fresh`).

    A review file that cannot be read counts as fresh, and so does every file when main's claims.yaml cannot be read or
    parsed, so a bad file never frees a slot.
    """
    review_dir = folder_dir / "reviews"
    if not review_dir.is_dir() or review_dir.is_symlink():
        return 0
    files = [p for p in review_dir.iterdir() if p.name.endswith(".yaml")]
    try:
        claims_raw = (folder_dir / "claims.yaml").read_bytes()
        raw_sha = hashlib.sha256(claims_raw).hexdigest()
        content_sha = _main_content_sha(claims_raw)
    except (OSError, GateError) as exc:
        print(f"note: cannot hash the content of {folder_dir.name}/claims.yaml, so every review counts as fresh: {exc}", file=sys.stderr)
        return len(files)
    fresh = 0
    for path in files:
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_REVIEW_YAML_BYTES:
                raise OSError
            text = path.read_text(encoding="utf-8")
            fresh += _review_text_is_fresh(text, raw_sha, content_sha)
        except (OSError, UnicodeDecodeError, GateError):
            fresh += 1
    return fresh


def classify_pr_files(
    files: list[dict[str, Any]],
    changed_files_count: int,
    repo_root: Path,
) -> FileClassification:
    """Classify the PR file list across core paper classes and Stage-1 data/reproduction/review classes."""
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
    trusted_verif_paths = [
        p
        for f in files
        for p in (str(f.get("filename") or ""), str(f.get("previous_filename") or ""))
        if p and (p.lstrip("./").split("/", 1)[0] == "trusted_verifications")
    ]
    if trusted_verif_paths:
        return FileClassification(
            "fail",
            reasons=[
                "pull request cannot touch trusted_verifications/: "
                + ", ".join(list(dict.fromkeys(trusted_verif_paths))[:5])
            ],
        )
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
    flag_reasons: list[str] = []

    for f in files:
        path = str(f.get("filename") or "")
        prev = f.get("previous_filename")
        status = str(f.get("status") or "")
        statuses.add(status)

        if isinstance(prev, str) and prev:
            if "/reproductions/" in prev or _match_entry_path(prev) is None:
                return FileClassification(
                    "fail",
                    reasons=[f"disallowed rename source path {prev!r}"],
                )
        if "/reproductions/" in path and status in ("removed", "renamed", "modified"):
            return FileClassification(
                "fail",
                reasons=[f"reproduction file {path} cannot be {status!r}; reproductions are append-only"],
            )

        matched = _match_entry_path(path)
        if matched is None:
            return FileClassification(
                "fail",
                reasons=[
                    f"invalid paper entry path {path!r}; expected papers/<PMCID[:7]>/<PMCID>/"
                    "{paper,experiments,claims,data}.yaml, reproductions/<lowercase_login>.yaml or reviews/<lowercase_login>.yaml"
                ],
            )
        shard, pmcid, rel_name = matched
        if shard != pmcid[:7]:
            return FileClassification(
                "fail",
                reasons=[f"shard {shard!r} does not match {pmcid[:7]!r} for {pmcid}"],
            )
        if isinstance(prev, str) and prev:
            prev_matched = _match_entry_path(prev)
            if prev_matched is None or prev_matched[:2] != (shard, pmcid):
                return FileClassification(
                    "fail",
                    reasons=[f"rename from {prev!r} to {path!r} crosses folders"],
                )
        if status in ("removed", "renamed"):
            flag_reasons.append(f"file {path} has status {status!r}; deletions and renames need owner")
        elif rel_name.startswith("reviews/") and status not in ("added", "modified"):
            flag_reasons.append(f"review file {path} has status {status!r}; a change of that kind needs owner")
        folders.add((shard, pmcid))
        by_name[rel_name] = f

    if len(folders) != 1:
        return FileClassification("fail", reasons=["pull request touches more than one paper folder"])

    shard, pmcid = next(iter(folders))
    rel_folder = f"papers/{shard}/{pmcid}"

    if len(files) > 1 and any(name.startswith("reviews/") and f.get("status") == "modified" for name, f in by_name.items()):
        return FileClassification(
            "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
            reasons=["a review amendment (review_amend rule) must change that one review file and nothing else"],
        )

    if flag_reasons:
        return FileClassification("flag", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=flag_reasons)

    if any(name.startswith("reproductions/") for name in by_name) and not REPRODUCTION_AUTO_MERGE:
        return FileClassification(
            "flag", pmcid=pmcid, shard=shard, folder=rel_folder,
            reasons=["reproduction receipts need owner review"],
        )
    if any(name.startswith("reviews/") for name in by_name) and not REVIEW_AUTO_MERGE and statuses != {"modified"}:
        return FileClassification(
            "flag", pmcid=pmcid, shard=shard, folder=rel_folder,
            reasons=["claim reviews need owner review"],
        )
    if not DATA_AUTO_MERGE and "data.yaml" in by_name:
        return FileClassification(
            "flag", pmcid=pmcid, shard=shard, folder=rel_folder,
            reasons=["data files need owner review"],
        )

    folder_dir = repo_root / rel_folder
    folder_exists_on_main = folder_dir.exists()
    core_on_main = folder_dir.is_dir() and all((folder_dir / name).is_file() for name in ENTRY_FILES)
    data_path_main = folder_dir / "data.yaml"
    data_exists_on_main = data_path_main.exists() or data_path_main.is_symlink()
    keys = set(by_name)

    if statuses == {"added"}:
        if keys == set(ENTRY_FILES):
            if folder_exists_on_main:
                return FileClassification("fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=[f"{rel_folder} already exists on main"])
            return FileClassification("new", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if keys == set(ENTRY_FILES) | {"data.yaml"}:
            if folder_exists_on_main:
                return FileClassification("fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=[f"{rel_folder} already exists on main"])
            return FileClassification("new_with_data", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if keys == {"data.yaml"}:
            if not core_on_main:
                return FileClassification("fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=[f"{rel_folder} core files do not exist on main"])
            if data_exists_on_main:
                return FileClassification("fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=[f"{rel_folder}/data.yaml already exists on main"])
            return FileClassification("data_add", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if len(keys) == 1 and next(iter(keys)).startswith("reproductions/"):
            if not core_on_main or not data_path_main.is_file():
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"{rel_folder}/data.yaml must exist on main before adding a reproduction"],
                )
            repro_dir = folder_dir / "reproductions"
            if repro_dir.is_symlink() or (repro_dir.exists() and not repro_dir.is_dir()):
                return FileClassification("fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=["reproductions on main must be a regular directory"])
            if repro_dir.is_dir():
                existing = [p for p in repro_dir.iterdir() if p.name.endswith(".yaml")]
                if len(existing) >= MAX_REPRODUCTION_FILES:
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/reproductions already has {len(existing)} files (cap {MAX_REPRODUCTION_FILES})"],
                    )
                new_fname = Path(next(iter(keys))).name
                if any(p.name.lower() == new_fname for p in existing):
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/reproductions/{new_fname} collides with an existing reproduction file"],
                    )
            return FileClassification("reproduction_add", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if len(keys) == 1 and next(iter(keys)).startswith("reviews/"):
            if not core_on_main:
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"{rel_folder} core files do not exist on main; a review needs a merged paper"],
                )
            review_dir = folder_dir / "reviews"
            if review_dir.is_symlink() or (review_dir.exists() and not review_dir.is_dir()):
                return FileClassification("fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=["reviews on main must be a regular directory"])
            if review_dir.is_dir():
                existing = [p for p in review_dir.iterdir() if p.name.endswith(".yaml")]
                if len(existing) >= REVIEW_MAX_FILES:
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/reviews already has {len(existing)} review files; no paper takes more than {REVIEW_MAX_FILES}"],
                    )
                fresh = _fresh_review_count(folder_dir)
                if fresh >= REVIEW_SLOTS:
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/reviews already has {fresh} reviews of the current claims; all {REVIEW_SLOTS} review slots are taken"],
                    )
                new_fname = Path(next(iter(keys))).name
                if any(p.name.lower() == new_fname for p in existing):
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/reviews/{new_fname} collides with an existing review file"],
                    )
            return FileClassification("review_add", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        return FileClassification(
            "fail",
            pmcid=pmcid,
            shard=shard,
            folder=rel_folder,
            reasons=[f"unsupported added file set: {sorted(keys)}"],
        )

    if statuses == {"modified"}:
        if len(keys) == 1 and next(iter(keys)).startswith("reviews/"):
            review_rel = next(iter(keys))
            review_path = folder_dir / review_rel
            if not core_on_main:
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"{rel_folder} core files do not exist on main; a review needs a merged paper"],
                )
            if (folder_dir / "reviews").is_symlink() or review_path.is_symlink() or not review_path.is_file():
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"review amendment target {rel_folder}/{review_rel} is not a regular file on main"],
                )
            return FileClassification("review_amend", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if keys == {"data.yaml"}:
            if not core_on_main or not data_path_main.is_file():
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"data edit target {rel_folder}/data.yaml does not exist on main"],
                )
            if (folder_dir / "reproductions").exists():
                return FileClassification(
                    "flag", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"{rel_folder} has reproduction receipts; a data edit needs owner review"],
                )
            return FileClassification("data_edit", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if 1 <= len(keys) <= 3 and keys.issubset(set(ENTRY_FILES)):
            if not folder_exists_on_main:
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"edit target {rel_folder} does not exist on main"],
                )
            return FileClassification("edit", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        return FileClassification(
            "fail",
            pmcid=pmcid,
            shard=shard,
            folder=rel_folder,
            reasons=[f"unsupported modified file set: {sorted(keys)}"],
        )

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


_YAML_SPECIAL_PLAIN_RE = re.compile(
    r"^(?:y|Y|yes|Yes|YES|n|N|no|No|NO|true|True|TRUE|false|False|FALSE|"
    r"on|On|ON|off|Off|OFF|null|Null|NULL|~|0[oOxXbB][0-9a-fA-F_]+|"
    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|"
    r"\d{4}-\d{2}-\d{2}(?:[Tt ]\d.*)?)$"
)
_YAML_FORBIDDEN_START_CHARS = ("?", "!", "&", "*", "%")


def _strip_yaml_comment_stdlib(text: str) -> str:
    """Strip YAML inline `#` comment only at start or after spaces (never `99#1`)."""
    if text.startswith("#"):
        return ""
    m = re.search(r" +#", text)
    return text[: m.start()] if m else text


def _scan_quoted_end_stdlib(text: str, start: int) -> int:
    """Return index of closing quote matching text[start], or -1 if unclosed on this line."""
    q = text[start]
    i = start + 1
    n = len(text)
    if q == '"':
        while i < n:
            ch = text[i]
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                return i
            i += 1
        return -1
    while i < n:
        if text[i] == "'":
            if i + 1 < n and text[i + 1] == "'":
                i += 2
                continue
            return i
        i += 1
    return -1


def _validate_single_line_value_stdlib(val: str, *, lineno: int) -> None:
    """Refuse tags/anchors/aliases, multiline quoted strings, or multiline flow collections starting at `val`."""
    s = val.lstrip(" ")
    if not s or s.startswith("#"):
        return
    if s[0] in _YAML_FORBIDDEN_START_CHARS:
        raise GateError(f"line {lineno}: YAML directive/tag/anchor/alias/explicit-key syntax is not allowed ({s[0]!r})")
    if s[0] in ("'", '"'):
        end = _scan_quoted_end_stdlib(s, 0)
        if end < 0:
            raise GateError(f"line {lineno}: multiline quoted string is not allowed in YAML")
        trailing = s[end + 1 :].lstrip(" ")
        if trailing and not trailing.startswith("#"):
            raise GateError(f"line {lineno}: unexpected trailing content after quoted YAML scalar")
        return
    if s[0] in ("{", "["):
        depth = 0
        i = 0
        n = len(s)
        while i < n:
            ch = s[i]
            if ch in ("'", '"'):
                end = _scan_quoted_end_stdlib(s, i)
                if end < 0:
                    raise GateError(f"line {lineno}: multiline quoted string inside flow collection")
                i = end + 1
                continue
            if ch == "#" and (i == 0 or s[i - 1] == " "):
                break
            if ch in ("{", "["):
                depth += 1
            elif ch in ("}", "]"):
                depth -= 1
                if depth == 0:
                    return
            i += 1
        if depth > 0:
            raise GateError(f"line {lineno}: multiline flow collection is not allowed in YAML")


def _unquote_yaml_key_stdlib(raw_key: str) -> str:
    k = raw_key.strip(" ")
    if len(k) >= 2 and k[0] == k[-1] and k[0] in ("'", '"'):
        inner = k[1:-1]
        if k[0] == '"':
            if "\\" in inner:
                raise GateError("backslash escapes inside double-quoted YAML keys are not allowed")
            return inner
        return inner.replace("''", "'")
    return k


def _parse_yaml_scalar_stdlib(raw_val: str, *, allow_quoted: bool = True, field_name: str = "value") -> str | None:
    s = raw_val.lstrip(" ")
    if not s or s.startswith("#"):
        return None
    if s[0] in _YAML_FORBIDDEN_START_CHARS:
        raise GateError(f"unsupported YAML syntax in {field_name}: {s!r}")
    if s[0] in ("'", '"'):
        end = _scan_quoted_end_stdlib(s, 0)
        if end < 0:
            raise GateError(f"unclosed quote in {field_name}")
        inner = s[1:end]
        trailing = s[end + 1 :].lstrip(" ")
        if trailing and not trailing.startswith("#"):
            raise GateError(f"unexpected trailing content after quoted {field_name}")
        if not allow_quoted:
            raise GateError(f"{field_name} must not be quoted")
        if s[0] == '"':
            if "\\" in inner:
                raise GateError(f"backslash escapes are not allowed in {field_name}")
            return inner
        return inner.replace("''", "'")
    s = _strip_yaml_comment_stdlib(s).strip(" ")
    if not s:
        return None
    if any(ch in s for ch in ("!", "&", "*", "{", "}", "[", "]", "'", '"')) or s[0] in ("|", ">", "?", "%", "@", "`"):
        raise GateError(f"unsupported YAML syntax in {field_name}: {s!r}")
    if field_name in ("paper_id", "provenance.contributor", "provenance.reviewer") and _YAML_SPECIAL_PLAIN_RE.fullmatch(s):
        raise GateError(f"{field_name} must not be an unquoted YAML boolean/null/number/date scalar ({s!r})")
    return s


def _split_mapping_line_stdlib(stripped: str, *, lineno: int) -> tuple[str, str] | None:
    """Split a mapping line `key: rest` respecting quoted keys; refuse multiline quoted keys."""
    if stripped[0] in ("'", '"'):
        end = _scan_quoted_end_stdlib(stripped, 0)
        if end < 0:
            raise GateError(f"line {lineno}: multiline quoted key/scalar is not allowed in YAML")
        after = stripped[end + 1 :].lstrip(" ")
        if after.startswith(":"):
            if stripped[0] == '"' and "\\" in stripped[1:end]:
                raise GateError(f"line {lineno}: backslash escapes inside double-quoted YAML keys are not allowed")
            return stripped[: end + 1], after[1:]
        return None
    if ":" not in stripped:
        return None
    idx = stripped.find(":")
    return stripped[:idx], stripped[idx + 1 :]


def extract_data_provenance_stdlib(
    raw_text: str,
    *,
    name_key: str = "contributor",
    id_key: str = "contributor_id",
    skip_blocks: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Stdlib-only linear parser extracting top-level paper_id and provenance.{name_key,id_key}.

    Lines under a top-level key named in `skip_blocks` (free-text lists such as a review's verdicts) are not read;
    the key must open a block, and the block ends at the next top-level key.
    """
    for bad, label in (
        ("\r", "carriage return"),
        ("\t", "tab character"),
        ("\x00", "NUL byte"),
        ("\x85", "NEL line break"),
        ("\u2028", "Unicode line separator"),
        ("\u2029", "Unicode paragraph separator"),
        ("\ufeff", "UTF-8 BOM"),
    ):
        if bad in raw_text:
            raise GateError(f"{label} is not allowed in YAML")

    paper_id: str | None = None
    contributor: str | None = None
    contributor_id: int | None = None
    seen_doc_content = False
    seen_doc_end = False
    seen_paper_id = False
    seen_provenance = False
    in_provenance = False
    prov_indent: int | None = None
    seen_contrib = False
    seen_contrib_id = False
    block_scalar_indent: int | None = None
    in_skipped_block = False

    for lineno, line in enumerate(raw_text.split("\n"), 1):
        raw_stripped = line.lstrip(" ")
        stripped = raw_stripped.rstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(raw_stripped)

        if in_skipped_block:
            if indent > 0 or stripped == "-" or stripped.startswith("- "):
                continue
            in_skipped_block = False

        if block_scalar_indent is not None:
            if indent > block_scalar_indent:
                continue
            block_scalar_indent = None

        if stripped == "---" or stripped.startswith("--- "):
            if indent != 0:
                raise GateError(f"line {lineno}: document start marker '---' must be at column 0")
            after_marker = stripped[3:].lstrip(" ")
            if after_marker and not after_marker.startswith("#"):
                raise GateError(f"line {lineno}: unexpected content after '---' document start marker")
            if seen_doc_content:
                raise GateError("multiple YAML documents are not allowed")
            continue
        if stripped == "..." or stripped.startswith("... "):
            if indent != 0:
                raise GateError(f"line {lineno}: document end marker '...' must be at column 0")
            after_marker = stripped[3:].lstrip(" ")
            if after_marker and not after_marker.startswith("#"):
                raise GateError(f"line {lineno}: unexpected content after '...' document end marker")
            seen_doc_end = True
            in_provenance = False
            continue
        if seen_doc_end:
            raise GateError(f"line {lineno}: unexpected YAML content after '...' document end marker")
        seen_doc_content = True

        # Guard every non-block-scalar line against tags, anchors, flow collections, multiline quotes, or nested dashes
        check_target = stripped
        had_seq_dash = False
        while check_target == "-" or check_target.startswith("- "):
            had_seq_dash = True
            check_target = check_target[1:].lstrip(" ")
        if check_target:
            if check_target[0] in _YAML_FORBIDDEN_START_CHARS:
                raise GateError(
                    f"line {lineno}: YAML directive/tag/anchor/alias/explicit-key syntax is not allowed ({check_target[0]!r})"
                )
            if check_target[0] in ("{", "["):
                raise GateError(f"line {lineno}: flow collection syntax is not allowed in YAML")
            kv = _split_mapping_line_stdlib(check_target, lineno=lineno)
            if kv is not None:
                val_part = kv[1].lstrip(" ")
                _validate_single_line_value_stdlib(val_part, lineno=lineno)
                val_clean = _strip_yaml_comment_stdlib(val_part).strip(" ")
                if val_clean and val_clean[0] in ("|", ">"):
                    if not re.fullmatch(r"[|>][+-]?\d*[+-]?", val_clean):
                        raise GateError(f"line {lineno}: unsupported block scalar header {val_clean!r}")
                    block_scalar_indent = indent
            else:
                _validate_single_line_value_stdlib(check_target, lineno=lineno)
                seq_clean = _strip_yaml_comment_stdlib(check_target).strip(" ")
                if had_seq_dash and seq_clean and seq_clean[0] in ("|", ">"):
                    if not re.fullmatch(r"[|>][+-]?\d*[+-]?", seq_clean):
                        raise GateError(f"line {lineno}: unsupported block scalar header {seq_clean!r}")
                    block_scalar_indent = indent

        if indent == 0:
            in_provenance = False
            if stripped.startswith("- ") or stripped == "-":
                continue
            kv0 = _split_mapping_line_stdlib(stripped, lineno=lineno)
            if kv0 is None:
                continue
            raw_key, rest = kv0
            key = _unquote_yaml_key_stdlib(raw_key)
            if key == "paper_id":
                if seen_paper_id:
                    raise GateError("duplicate top-level paper_id")
                seen_paper_id = True
                paper_id = _parse_yaml_scalar_stdlib(rest, field_name="paper_id")
            elif key in skip_blocks:
                if _strip_yaml_comment_stdlib(rest).strip(" "):
                    raise GateError(f"top-level {key} must be a block")
                in_skipped_block = True
            elif key == "provenance":
                if seen_provenance:
                    raise GateError("duplicate top-level provenance block")
                seen_provenance = True
                rest_clean = _strip_yaml_comment_stdlib(rest).strip(" ")
                if rest_clean:
                    raise GateError("top-level provenance must be a block mapping")
                in_provenance = True
                prov_indent = None
            continue

        if not in_provenance:
            continue
        if prov_indent is None:
            prov_indent = indent
        elif indent < prov_indent:
            in_provenance = False
            continue
        elif indent > prov_indent:
            raise GateError("unexpected nested indentation inside provenance block")

        if stripped.startswith("- ") or stripped == "-":
            raise GateError("invalid entry inside provenance block")
        sub_kv = _split_mapping_line_stdlib(stripped, lineno=lineno)
        if sub_kv is None:
            raise GateError("invalid entry inside provenance block")
        sub_key_raw, sub_rest = sub_kv
        sub_key = _unquote_yaml_key_stdlib(sub_key_raw)
        if sub_key == name_key:
            if seen_contrib:
                raise GateError(f"duplicate provenance.{name_key}")
            seen_contrib = True
            contributor = _parse_yaml_scalar_stdlib(sub_rest, field_name=f"provenance.{name_key}")
        elif sub_key == id_key:
            if seen_contrib_id:
                raise GateError(f"duplicate provenance.{id_key}")
            seen_contrib_id = True
            raw_uid = _parse_yaml_scalar_stdlib(
                sub_rest, allow_quoted=False, field_name=f"provenance.{id_key}"
            )
            if raw_uid is None or not re.fullmatch(r"[1-9][0-9]*", raw_uid):
                raise GateError(f"provenance.{id_key} must be a canonical positive integer, got {raw_uid!r}")
            contributor_id = int(raw_uid)

    return {
        "paper_id": paper_id,
        "contributor": contributor,
        "contributor_id": contributor_id,
    }


def _cross_check_data_provenance(raw_bytes: bytes, parsed_doc: Any, *, label: str) -> list[str]:
    """Fail closed if PyYAML (_NoAliasLoader) and extract_data_provenance_stdlib disagree on provenance."""
    if not isinstance(parsed_doc, dict):
        return [f"{label} must be a YAML mapping"]
    prov = parsed_doc.get("provenance")
    if not isinstance(prov, dict):
        return [f"{label} must contain a provenance mapping"]
    py_paper_id = parsed_doc.get("paper_id")
    py_contrib = prov.get("contributor")
    py_uid = prov.get("contributor_id")
    if type(py_paper_id) is not str:
        return [f"{label} paper_id must be a string, got {type(py_paper_id).__name__}"]
    if type(py_contrib) is not str:
        return [f"{label} provenance.contributor must be a string, got {type(py_contrib).__name__}"]
    if type(py_uid) is not int:
        return [f"{label} provenance.contributor_id must be an integer, got {type(py_uid).__name__}"]
    try:
        std = extract_data_provenance_stdlib(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, GateError) as exc:
        return [f"{label} stdlib parser refused YAML: {exc}"]
    if (
        std.get("paper_id") != py_paper_id
        or std.get("contributor") != py_contrib
        or std.get("contributor_id") != py_uid
        or type(std.get("paper_id")) is not str
        or type(std.get("contributor")) is not str
        or type(std.get("contributor_id")) is not int
    ):
        return [
            f"{label} provenance parser mismatch between PyYAML and stdlib parser "
            f"(PyYAML={(py_paper_id, py_contrib, py_uid)!r}, "
            f"stdlib={(std.get('paper_id'), std.get('contributor'), std.get('contributor_id'))!r})"
        ]
    return []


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
    has_blocked_reason = False
    allowed_blocked = (
        "",
        "no",
        "none",
        "the step, one heading from docs/join.md, and the reason.",
    )
    for raw_line in text.split("\n"):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if m_paper is None:
            m_paper = BODY_PAPER_RE.match(line)
        m_blocked = BODY_BLOCKED_RE.match(line)
        if m_blocked and m_blocked.group(1).strip(" \t").lower() not in allowed_blocked:
            has_blocked_reason = True
    problems: list[str] = []
    if not m_paper or m_paper.group(1) != pmcid:
        problems.append(f"PR body must contain `Paper: {pmcid}` on its own line")
    if has_blocked_reason:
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


def check_soft_limits(
    raw_blobs: dict[str, bytes],
    docs: dict[str, Any],
    *,
    classification: FileClassification | None = None,
) -> list[str]:
    """Check owner-ruled auto-merge limits (400 KB/core file, 400 claims, 2000-char strings, etc.)."""
    reasons: list[str] = []
    kind = classification.kind if classification is not None else None
    check_core = kind in (None, "new", "new_with_data", "edit")

    if check_core:
        for name in ENTRY_FILES:
            raw = raw_blobs.get(name)
            if raw is not None and len(raw) > MAX_FILE_BYTES:
                reasons.append(f"{name} is {len(raw)} bytes, above the {MAX_FILE_BYTES}-byte auto-merge limit")
        claims_doc = docs.get("claims") or {}
        claims_list = claims_doc.get("claims") if isinstance(claims_doc, dict) else []
        if isinstance(claims_list, list) and len(claims_list) > MAX_CLAIMS:
            reasons.append(f"entry has {len(claims_list)} claims, above the {MAX_CLAIMS}-claim auto-merge limit")
        citations = claims_doc.get("citations") if isinstance(claims_doc, dict) else []
        if isinstance(citations, list) and len(citations) > MAX_CITATIONS:
            reasons.append(f"entry has {len(citations)} citations, above the {MAX_CITATIONS}-citation auto-merge limit")
        for stem in ("paper", "experiments", "claims"):
            doc = docs.get(stem)
            if doc is not None:
                max_len = _max_string_len(doc)
                if max_len > MAX_STRING_CHARS:
                    reasons.append(
                        f"{stem}.yaml has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit"
                    )

    if kind in ("new_with_data", "data_add", "data_edit"):
        if "data" not in docs:
            raise GateError(f"missing parsed data.yaml document for classification {kind!r}")
        max_len = _max_string_len(docs["data"])
        if max_len > MAX_STRING_CHARS:
            reasons.append(f"data.yaml has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit")
    if kind == "reproduction_add":
        if classification is None or not classification.files_by_name:
            raise GateError("missing reproduction file classification in check_soft_limits")
        repro_rel = next(iter(classification.files_by_name))
        repro_doc = (docs.get("reproductions") or {}).get(repro_rel)
        if repro_doc is None:
            raise GateError(f"missing parsed {repro_rel} document for reproduction_add")
        max_len = _max_string_len(repro_doc)
        if max_len > MAX_STRING_CHARS:
            reasons.append(
                f"{repro_rel} has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit"
            )
    if kind in ("review_add", "review_amend"):
        if classification is None or not classification.files_by_name:
            raise GateError("missing review file classification in check_soft_limits")
        review_rel = next(iter(classification.files_by_name))
        review_doc = (docs.get("reviews") or {}).get(review_rel)
        if review_doc is None:
            raise GateError(f"missing parsed {review_rel} document for {kind}")
        max_len = _max_string_len(review_doc)
        if max_len > MAX_STRING_CHARS:
            reasons.append(
                f"{review_rel} has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit"
            )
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


def _validate_rel_in_folder(rel: str) -> int | None:
    """Return hard byte cap for a valid relative path inside a paper folder, or None if disallowed."""
    if rel in ENTRY_FILES:
        return MAX_FETCH_BLOB_BYTES
    if rel == "data.yaml":
        return MAX_DATA_YAML_BYTES
    if REPRO_REL_RE.fullmatch(rel):
        return MAX_REPRO_YAML_BYTES
    if REVIEW_REL_RE.fullmatch(rel):
        return MAX_REVIEW_YAML_BYTES
    return None


def _ls_tree_folder(
    bare: Path,
    rev: str,
    folder: str,
    *,
    with_sizes: bool = False,
) -> tuple[dict[str, tuple[str, str, str, int | None]] | None, list[str]]:
    args = ["ls-tree", "-r"]
    if with_sizes:
        args.append("-l")
    args.extend([rev, "--", f"{folder}/"])
    ls_proc = _git(bare, *args, check=False)
    if ls_proc.returncode != 0:
        return None, [f"git ls-tree failed for {folder} at {rev}"]
    entries: dict[str, tuple[str, str, str, int | None]] = {}
    prefix = f"{folder}/"
    for line in ls_proc.stdout.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        meta, path = line.split("\t", 1)
        parts = meta.split()
        expected_parts = 4 if with_sizes else 3
        if len(parts) != expected_parts:
            return None, [f"unexpected ls-tree line: {line!r}"]
        mode, obj_type, blob_sha = parts[:3]
        if not path.startswith(prefix):
            return None, [f"unexpected tree path {path!r}"]
        rel = path[len(prefix) :]
        max_bytes = _validate_rel_in_folder(rel)
        if max_bytes is None:
            return None, [f"disallowed file path {path!r} inside {folder}"]
        if mode != "100644" or obj_type != "blob":
            return None, [f"{path}: must be a regular blob of mode 100644 (got mode={mode}, type={obj_type})"]
        size: int | None = None
        if with_sizes:
            size_str = parts[3]
            if size_str == "-" or not size_str.isdigit():
                return None, [f"{path}: missing blob size (possibly over {max_bytes} bytes)"]
            size = int(size_str)
            if size > max_bytes:
                return None, [f"{path}: size {size} exceeds hard limit {max_bytes} bytes"]
        entries[rel] = (mode, obj_type, blob_sha, size)
    return entries, []


def fetch_and_verify_blobs(
    remote_url: str,
    pr_number: int,
    head_sha: str,
    classification: FileClassification,
    repo_root: Path,
    *,
    allow_local_remote: bool = False,
) -> tuple[dict[str, bytes] | None, list[str]]:
    """Bare fetch PR head (blobless for graph/diff, then depth-1 blob-limited for folder blobs) and verify."""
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
        api_paths = {str(f.get("filename") or "") for f in classification.files_by_name.values()}
        outside_git = [p for p in git_changed if p not in api_paths]
        if not git_changed or outside_git:
            return None, [
                f"git diff from merge-base touches disallowed path(s): {', '.join(outside_git[:5]) or 'none'}"
            ]
        if set(git_changed) != api_paths:
            return None, ["git diff from merge-base does not match pull request API file list; update your branch from main"]

        api_rel_names = set(classification.files_by_name)
        base_tree: dict[str, tuple[str, str, str, int | None]] = {}
        main_tree: dict[str, tuple[str, str, str, int | None]] = {}

        if classification.kind in ("new", "new_with_data"):
            at_base = _git(bare, "rev-parse", "--verify", f"{merge_base}:{classification.folder}", check=False)
            if at_base.returncode == 0:
                return None, [f"{classification.folder} already exists at merge-base"]
            at_main = _git(bare, "rev-parse", "--verify", f"refs/heads/trusted_main:{classification.folder}", check=False)
            if at_main.returncode == 0:
                return None, [f"{classification.folder} already exists on main"]
        else:
            base_tree_res, base_errs = _ls_tree_folder(bare, merge_base, classification.folder)
            if base_errs or base_tree_res is None:
                return None, base_errs
            main_tree_res, main_errs = _ls_tree_folder(bare, "refs/heads/trusted_main", classification.folder)
            if main_errs or main_tree_res is None:
                return None, main_errs
            base_tree = base_tree_res
            main_tree = main_tree_res

            for name in ENTRY_FILES:
                if name not in base_tree or name not in main_tree:
                    return None, [f"{name}: missing at merge-base or main; update your branch from main"]

            if classification.kind == "data_add":
                if "data.yaml" in base_tree or "data.yaml" in main_tree:
                    return None, ["data.yaml: already exists at merge-base or main; update your branch from main"]
            elif classification.kind in ("data_edit", "reproduction_add"):
                if "data.yaml" not in base_tree or "data.yaml" not in main_tree:
                    return None, ["data.yaml: missing at merge-base or main; update your branch from main"]

            if classification.kind == "reproduction_add":
                new_repro_rel = next(iter(api_rel_names))
                if any(r.lower() == new_repro_rel for r in base_tree) or any(r.lower() == new_repro_rel for r in main_tree):
                    return None, [f"{new_repro_rel}: already exists at merge-base or main; update your branch from main"]

            if classification.kind == "review_add":
                new_review_rel = next(iter(api_rel_names))
                if any(r.lower() == new_review_rel for r in base_tree) or any(r.lower() == new_review_rel for r in main_tree):
                    return None, [f"{new_review_rel}: already exists at merge-base or main; update your branch from main"]

            for rel, main_meta in main_tree.items():
                base_meta = base_tree.get(rel)
                if base_meta is None or base_meta[2] != main_meta[2]:
                    return None, [f"{rel}: changed on main since this branch diverged; update your branch from main"]
            for rel in base_tree:
                if rel not in main_tree:
                    return None, [f"{rel}: removed on main since this branch diverged; update your branch from main"]

        # Fetch only the tip commit's blobs (bounded by depth=1 and blob:limit).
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

        entries, ls_errs = _ls_tree_folder(head_bare, head_sha, classification.folder, with_sizes=True)
        if ls_errs or entries is None:
            return None, ls_errs

        if not set(ENTRY_FILES).issubset(entries):
            return None, [f"{classification.folder}: missing required core files {list(ENTRY_FILES)}"]

        if classification.kind == "new":
            if set(entries) != set(ENTRY_FILES):
                return None, [f"{classification.folder}: expected exact files {list(ENTRY_FILES)}, found {sorted(entries)}"]
        elif classification.kind == "new_with_data":
            expected = set(ENTRY_FILES) | {"data.yaml"}
            if set(entries) != expected:
                return None, [f"{classification.folder}: expected exact files {sorted(expected)}, found {sorted(entries)}"]
        else:
            expected_head = set(main_tree) | api_rel_names
            if set(entries) != expected_head:
                return None, [f"{classification.folder}: head tree {sorted(entries)} does not match expected {sorted(expected_head)}"]
            if classification.kind in ("data_add", "data_edit", "reproduction_add") and "data.yaml" not in entries:
                return None, [f"{classification.folder}: missing data.yaml"]

        repro_entries = [rel for rel in entries if rel.startswith("reproductions/")]
        if len(repro_entries) > MAX_REPRODUCTION_FILES:
            return None, [f"{classification.folder}: has {len(repro_entries)} reproduction files, exceeding cap of {MAX_REPRODUCTION_FILES}"]
        if len({r.lower() for r in repro_entries}) != len(repro_entries):
            return None, [f"{classification.folder}: case-colliding filenames in reproductions/"]

        review_entries = [rel for rel in entries if rel.startswith("reviews/")]
        if len(review_entries) > REVIEW_MAX_FILES:
            return None, [f"{classification.folder}: has {len(review_entries)} review files, exceeding the cap of {REVIEW_MAX_FILES}"]
        if classification.kind == "review_add":
            fresh_on_main = _fresh_review_count(repo_root / classification.folder)
            if fresh_on_main + 1 > REVIEW_SLOTS:
                return None, [f"{classification.folder}: has {fresh_on_main} reviews of the current claims, exceeding the {REVIEW_SLOTS} review slots"]
        if len({r.lower() for r in review_entries}) != len(review_entries):
            return None, [f"{classification.folder}: case-colliding filenames in reviews/"]

        # Verify API blob SHAs for changed files and main/merge-base SHAs for every unchanged file
        for rel, (_, _, blob_sha, _) in sorted(entries.items()):
            if rel in classification.files_by_name:
                api_sha = classification.files_by_name[rel].get("sha")
                if api_sha and api_sha != blob_sha:
                    return None, [f"{rel}: blob SHA {blob_sha} does not match pull request API SHA {api_sha}"]
            else:
                if rel not in main_tree or main_tree[rel][2] != blob_sha:
                    return None, [f"{rel}: differs from main; update your branch from main"]
                if rel not in base_tree or base_tree[rel][2] != blob_sha:
                    return None, [f"{rel}: differs from merge-base; update your branch from main"]
                main_sha_proc = _git(repo_root, "rev-parse", f"HEAD:{classification.folder}/{rel}", check=False)
                if main_sha_proc.returncode != 0:
                    return None, [f"{rel}: could not resolve blob on main"]
                if blob_sha != main_sha_proc.stdout.decode("ascii").strip():
                    return None, [f"{rel}: differs from main checkout; update your branch from main"]

        # Read blobs with lazy fetch disabled (GIT_NO_LAZY_FETCH=1)
        raw_blobs: dict[str, bytes] = {}
        for rel, (_, _, blob_sha, _) in sorted(entries.items()):
            max_bytes = _validate_rel_in_folder(rel) or MAX_FETCH_BLOB_BYTES
            exists = _git(head_bare, "cat-file", "-e", blob_sha, check=False)
            if exists.returncode != 0:
                return None, [f"{rel}: blob omitted by size filter (exceeds {MAX_FETCH_BLOB_BYTES} bytes)"]
            cat = _git(head_bare, "cat-file", "blob", blob_sha, check=False)
            if cat.returncode != 0:
                return None, [f"{rel}: could not read blob {blob_sha}"]
            if len(cat.stdout) > max_bytes:
                return None, [f"{rel}: blob size {len(cat.stdout)} exceeds hard limit {max_bytes} bytes"]
            raw_blobs[rel] = cat.stdout

        return raw_blobs, []


def _is_ghost_user(user: Any) -> bool:
    if not isinstance(user, dict):
        return False
    uid = user.get("id")
    login = user.get("login")
    return uid == GHOST_USER_ID or (isinstance(login, str) and login.lower() == GHOST_USER_LOGIN)


def lookup_original_contributor_id(api: GitHubAPI, repo_root: Path, path_or_folder: str) -> int | None:
    """Find the numeric GitHub user.id of the merged PR whose merge_commit_sha added target YAML on main.

    The history is followed across exact renames only (`-M100%`), so a folder move is not read as the file's first add
    and a new file that merely resembles an existing one is not read as its copy. A file added more than
    once (deleted and re-added) is ambiguous and returns None.
    """
    rel_path = path_or_folder if path_or_folder.endswith(".yaml") else f"{path_or_folder}/paper.yaml"
    proc = _git(repo_root, "log", "--follow", "-M100%", "--diff-filter=A", "--format=%H", "--", rel_path, check=False)
    if proc.returncode != 0:
        return None
    adds = proc.stdout.decode("ascii", errors="replace").split()
    if len(adds) != 1 or not SHA_RE.fullmatch(adds[0]):
        return None
    commit_sha = adds[0]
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
    uid = user.get("id") if isinstance(user, dict) else None
    if isinstance(uid, int) and not isinstance(uid, bool):
        return uid
    return None


# ---------------------------------------------------------------- comment rendering


def _safe_fence(text: str) -> str:
    longest = max((len(m.group(0)) for m in BACKTICK_RUN_RE.finditer(text)), default=0)
    return "`" * max(3, longest + 1)


def _break_mentions(text: str) -> str:
    return MENTION_RE.sub("`@`", text)


def _coerce_summary_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if math.isfinite(val) else default
    if isinstance(val, str):
        text = val.strip()
        if len(text) <= MAX_INT_TEXT:
            try:
                return int(text)
            except ValueError:
                return default
    return default


def _coerce_summary_int_list(raw: Any) -> list[int]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[int] = []
    for item in raw:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            out.append(item)
        elif isinstance(item, float) and math.isfinite(item):
            out.append(int(item))
        elif isinstance(item, str):
            text = item.strip()
            if len(text) <= MAX_INT_TEXT:
                try:
                    out.append(int(text))
                except ValueError:
                    continue
    return out


def _format_completeness_summary(comp: Any) -> str | None:
    """Format a compact, non-quoting completeness summary line for sticky PR comments."""
    if not isinstance(comp, dict) or comp.get("status") != "checked":
        return None
    n_claims = _coerce_summary_int(comp.get("n_claims"))
    n_figures = _coerce_summary_int(comp.get("n_figures"))
    n_tables = _coerce_summary_int(comp.get("n_tables"))
    word_count = _coerce_summary_int(comp.get("word_count"))
    stat_sents = _coerce_summary_int(comp.get("result_stat_sentences"))
    line = (
        f"Completeness: {n_claims} claim(s), {n_figures} main figure(s), "
        f"{n_tables} main table(s), ~{word_count} words, "
        f"{stat_sents} quantitative result sentence(s)"
    )
    uncovered_figs = _coerce_summary_int_list(comp.get("uncovered_figures"))
    uncovered_tabs = _coerce_summary_int_list(comp.get("uncovered_tables"))
    uncovered_bits: list[str] = []
    if uncovered_figs:
        uncovered_bits.append(f"figures {', '.join(str(x) for x in uncovered_figs)}")
    if uncovered_tabs:
        uncovered_bits.append(f"tables {', '.join(str(x) for x in uncovered_tabs)}")
    if uncovered_bits:
        line += f"; uncovered: {'; '.join(uncovered_bits)}"
    raw_sparse = comp.get("sparse_flag")
    sparse_flag = (
        raw_sparse
        if isinstance(raw_sparse, bool)
        else (bool(raw_sparse) if isinstance(raw_sparse, (int, float)) and math.isfinite(raw_sparse) else False)
    )
    if sparse_flag:
        line += " (advisory: sparse entry)"
    return line + "."


def render_sticky_comment(verdict: str, pmcid: str, checked_sha: str, summary: dict[str, Any]) -> str:
    """Render a hardened sticky comment with safe fencing, broken @-mentions, and anchored footer."""
    mode = summary.get("mode") or "entry"
    reasons = [str(r) for r in (summary.get("reasons") or [])]
    merged = summary.get("merged") is True
    raw_body_hash = summary.get("body_hash")
    body_hash = raw_body_hash if isinstance(raw_body_hash, str) and BODY_HASH_RE.fullmatch(raw_body_hash) else None
    merge_403 = summary.get("merge_403") is True
    pr_number = summary.get("pr_number")
    pr_arg = str(pr_number) if isinstance(pr_number, int) and not isinstance(pr_number, bool) and pr_number > 0 else "<pr-number>"

    if verdict == "merge" and summary.get("post_merge_failed"):
        headline = f"**Merged, but post-merge check failed** (`{pmcid}`, `{checked_sha[:12]}`)."
    elif verdict == "merge" and merged:
        headline = f"**Paper gate passed and merged** (`{pmcid}`, `{checked_sha[:12]}`)."
    elif verdict == "merge":
        headline = f"**Paper gate passed** (`{pmcid}`, `{checked_sha[:12]}`)."
    elif verdict == "suggest":
        if mode in ("new", "new_with_data"):
            headline = (
                f"**Entry needs fuller coverage before merge** (`{pmcid}`, `{checked_sha[:12]}`).\n\n"
                "Checks passed, but claim coverage is below 1.00 claims/figure on a multi-figure research paper "
                "with uncovered main figures. Ask your agent to walk through the remaining `## Results` "
                "subsections and extract claims from the uncovered figures and tables, then re-push to this "
                "pull request."
            )
        else:
            headline = (
                f"**Suggestion passed checks** (`{pmcid}`, `{checked_sha[:12]}`).\n\n"
                f"The original contributor (or repository owner) can approve and merge this exact commit by commenting:\n\n"
                f"```text\na4b-approve {checked_sha}\n```"
            )
    elif verdict == "flag":
        headline = f"**Needs owner review** (`{pmcid or 'paper entry'}`, `{checked_sha[:12]}`)."
    else:
        headline = f"**Paper gate failed** (`{pmcid or 'pull request'}`, `{checked_sha[:12]}`)."

    prefix_parts = [STICKY_MARKER, headline]
    suffix_parts: list[str] = []
    if merge_403:
        suffix_parts.append(
            f"To update this branch with `main`, run `gh pr update-branch {pr_arg}` or press **Update branch** "
            "on GitHub; the paper gate will re-run automatically once updated. "
            "(HTTP 403 on merge is commonly caused by a fork branch behind `main` across workflow changes, "
            "though 403 can also have other causes such as branch protection or permissions.)"
        )
    if summary.get("not_checked"):
        suffix_parts.append(
            "If Europe PMC was temporarily unavailable or a check timed out, the gate retries automatically "
            "(up to 2 retries per 24 hours; retries reset after 24 hours), or close and reopen this pull request to re-run now."
        )
    elif summary.get("retry_status") in RETRY_STATUSES and not merge_403:
        suffix_parts.append(
            "The merge step did not finish for a reason outside this pull request, such as another merge landing first. "
            "The gate retries automatically (up to 2 retries per 24 hours); no action is needed."
        )
    if summary.get("pages_dispatch_failed"):
        suffix_parts.append("Note: automatic site rebuild dispatch failed; the scheduled rebuild will pick up this entry.")
    completeness_line = _format_completeness_summary(summary.get("completeness"))
    if completeness_line:
        suffix_parts.append(completeness_line)

    footer_bits = [f"mode: {mode}", f"sha: {checked_sha}"]
    if body_hash:
        footer_bits.append(f"body: {body_hash}")
    retry_status = "not_checked" if summary.get("not_checked") else summary.get("retry_status")
    if merge_403:
        footer_bits.append(f"status: {MERGE_STATUS_403}")
    elif retry_status in RETRY_STATUSES:
        footer_bits.append(f"status: {retry_status}")
    footer = "_" + " · ".join(footer_bits) + "_"
    suffix_parts.append(footer)

    prefix_text = "\n\n".join(prefix_parts)
    suffix_text = "\n\n".join(suffix_parts)

    if reasons:
        detail_text = "\n".join(f"- {_break_mentions(r)}" for r in reasons)
        fence = _safe_fence(detail_text)
        # Reserve space for prefix, suffix (including anchored footer), separators, and fence wrapper.
        overhead = len(prefix_text) + len(suffix_text) + 4 + len(fence) * 2 + len("text\n\n")
        budget = MAX_COMMENT_CHARS - overhead
        if budget > 0 and len(detail_text) > budget:
            trunc_marker = "\n...(truncated)"
            keep = max(0, budget - len(trunc_marker))
            detail_text = detail_text[:keep] + trunc_marker
            fence = _safe_fence(detail_text)
        if budget > 0:
            body = f"{prefix_text}\n\n{fence}text\n{detail_text}\n{fence}\n\n{suffix_text}"
        else:
            body = f"{prefix_text}\n\n{suffix_text}"
    else:
        body = f"{prefix_text}\n\n{suffix_text}"

    if len(body) > MAX_COMMENT_CHARS:
        # Preserve the anchored final-line footer even under extreme headline/suffix length.
        keep = max(0, MAX_COMMENT_CHARS - len(footer) - len("\n\n...(truncated)\n\n"))
        body = body[:keep] + "\n\n...(truncated)\n\n" + footer
    return body


# ---------------------------------------------------------------- subcommands


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _filter_recent_runs(
    runs: list[dict[str, Any]],
    *,
    cutoff: datetime,
    exclude_run_id: str = "",
) -> list[dict[str, Any]]:
    recent: list[dict[str, Any]] = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        if exclude_run_id and str(run.get("id") or "") == exclude_run_id:
            continue
        created = _parse_iso_utc(run.get("created_at"))
        # Fail closed when created_at is absent/malformed; drop only clearly older runs.
        if created is not None and created < cutoff:
            continue
        recent.append(run)
    return recent


def _extract_run_pr_number(run: dict[str, Any], repo: str) -> int | None:
    for field_name in ("display_title", "name"):
        m = _RUN_PR_RE.fullmatch(str(run.get(field_name) or "").strip())
        if m:
            return int(m.group(1))
    prs = run.get("pull_requests")
    if isinstance(prs, list):
        for item in prs:
            if not isinstance(item, dict):
                continue
            base_repo = (item.get("base") or {}).get("repo") or {}
            if not str(base_repo.get("url") or "").endswith(f"/repos/{repo}"):
                continue
            num = item.get("number")
            if isinstance(num, int) and not isinstance(num, bool) and num > 0:
                return num
    return None


def _comment_rate_exceeded(api: GitHubAPI, actor_login: str) -> bool:
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=TRIGGER_RATE_WINDOW_HOURS)
    since_iso = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")
    runs = api.list_recent_workflow_runs(actor=actor_login, event="issue_comment", since_iso=since_iso)
    recent = _filter_recent_runs(runs, cutoff=cutoff, exclude_run_id=os.environ.get("GITHUB_RUN_ID", ""))
    return len(recent) >= COMMENT_TRIGGER_MAX_PER_ACTOR_PER_HOUR


def _list_pushed_runs(api: GitHubAPI, actor_login: str) -> list[dict[str, Any]]:
    """One page (PUSH_RUNS_PER_PAGE, newest first) of the actor's pull_request_target runs from the last rate window."""
    since = datetime.now(timezone.utc) - timedelta(hours=TRIGGER_RATE_WINDOW_HOURS)
    return api.list_recent_workflow_runs(
        actor=actor_login, event="pull_request_target", since_iso=since.strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def _push_rate_exceeded(api: GitHubAPI, actor_login: str, runs: list[dict[str, Any]] | None = None) -> bool:
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=TRIGGER_RATE_WINDOW_HOURS)
    if runs is None:
        runs = _list_pushed_runs(api, actor_login)
    recent = _filter_recent_runs(runs, cutoff=cutoff, exclude_run_id=os.environ.get("GITHUB_RUN_ID", ""))
    if len(runs) < PUSH_RUNS_PER_PAGE:
        recent = [run for run in recent if run.get("conclusion") != "skipped"]
    if len(recent) < PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR:
        return False
    excusable = {
        _extract_run_pr_number(run, api.repo)
        for run in recent
        if run.get("conclusion") == "success" and _extract_run_pr_number(run, api.repo) is not None
    }
    if len(recent) - len(excusable) >= PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR:
        return True
    closed_prs = api.list_recent_closed_prs()
    merged_prs = {
        p["number"]
        for p in closed_prs
        if isinstance(p, dict)
        and isinstance(p.get("number"), int)
        and not isinstance(p.get("number"), bool)
        and p.get("merged_at")
    }
    excused_merged_prs: set[int] = set()
    counted = 0
    for run in recent:
        run_pr = _extract_run_pr_number(run, api.repo)
        if (
            run.get("conclusion") == "success"
            and run_pr is not None
            and run_pr in merged_prs
            and run_pr not in excused_merged_prs
        ):
            excused_merged_prs.add(run_pr)
            continue
        counted += 1
    return counted >= PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR


def _run_sort_key(run: dict[str, Any]) -> tuple[datetime, int]:
    created = _parse_iso_utc(run.get("created_at")) or datetime.max.replace(tzinfo=timezone.utc)
    rid = run.get("id")
    return created, rid if isinstance(rid, int) and not isinstance(rid, bool) else 0


def _gates_ahead(
    api: GitHubAPI, actor_login: str, author_id: int, pushed: list[dict[str, Any]] | None = None
) -> int:
    """Active paper gate runs of this author that started before the current run, from pushes and from the sweep.

    `pushed` is the actor's run page the rate check already read; its window is wider, so older runs are dropped here.
    A full page may hide runs, so it counts as the cap."""
    since = datetime.now(timezone.utc) - timedelta(minutes=GATE_CONCURRENCY_WINDOW_MINUTES)
    since_iso = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    own_id = os.environ.get("GITHUB_RUN_ID", "")
    if pushed is None:
        pushed = api.list_recent_workflow_runs(actor=actor_login, event="pull_request_target", since_iso=since_iso)
    if len(pushed) >= PUSH_RUNS_PER_PAGE:
        return MAX_CONCURRENT_GATES_PER_AUTHOR
    pushed = _filter_recent_runs(pushed, cutoff=since)
    own = next((r for r in pushed if str(r.get("id")) == own_id), None)
    own_key = _run_sort_key(own) if own is not None else None
    key = f"id-{author_id}"

    def ahead(run: dict[str, Any]) -> bool:
        if str(run.get("id")) == own_id or run.get("status") not in ACTIVE_RUN_STATUSES:
            return False
        return own_key is None or _run_sort_key(run) < own_key

    n = sum(1 for r in pushed if ahead(r))
    dispatched = api.list_recent_dispatch_runs(since_iso=since_iso)
    if len(dispatched) >= PUSH_RUNS_PER_PAGE:
        return MAX_CONCURRENT_GATES_PER_AUTHOR
    for run in dispatched:
        title = str(run.get("display_title") or run.get("name") or "").split()
        if title[:2] and title[0] == "Paper" and title[-1] == key and ahead(run):
            n += 1
    return n


def run_pushbound(
    api: GitHubAPI,
    actor_login: str,
    *,
    owner_login: str | None = None,
    author_id: int | None = None,
) -> bool:
    """Stdlib-only bound on pull_request_target runs per triggering account. True means the gate may start."""
    owner = owner_login or api.repo.split("/", 1)[0]
    login = validate_login(actor_login)
    if not login:
        raise GateError(f"invalid workflow actor: {actor_login!r}")
    if login == owner:
        return True
    pushed = _list_pushed_runs(api, login)
    if not _push_rate_exceeded(api, login, pushed):
        if author_id is None or _gates_ahead(api, login, author_id, pushed) < MAX_CONCURRENT_GATES_PER_AUTHOR:
            return True
        message = (
            f"Paper gate is waiting for this push: {login} already has {MAX_CONCURRENT_GATES_PER_AUTHOR} gate runs "
            "active. The pull request is queued: the sweep gates it when a run finishes, so no action is needed."
        )
    else:
        message = (
            f"Paper gate did not start for this push: {login} has reached {PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR} "
            f"pull request runs in {TRIGGER_RATE_WINDOW_HOURS} hour. The pull request is queued: the sweep gates "
            "open pull requests one after another, so no action is needed."
        )
    print(f"::warning title=Paper gate rate limit::{message}", file=sys.stderr)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(message + "\n")
    return False


QUEUED_MARKER = "<!-- a4b-paper-gate-queued -->"
QUEUED_LABEL = "gate-queued"
QUEUED_BODY = (
    QUEUED_MARKER + "\n"
    "**Paper gate: queued.** This account has many pull requests being checked, so this one waits its turn. "
    "The gate will check it automatically and post the result here. No action is needed, with one exception: "
    "if you closed and reopened this pull request to re-run a check that did not finish, and the same commit and "
    "description were already retried twice in the last 24 hours, push a new commit instead, because the automatic "
    "check does not retry that case again until those 24 hours have passed."
)
QUEUED_DONE_BODY = (
    QUEUED_MARKER + "\n"
    "**Paper gate: checked.** The gate has run on this pull request. See the gate comment for the result."
)


def _is_gate_bot(comment: dict[str, Any]) -> bool:
    user = comment.get("user")
    return (
        isinstance(user, dict)
        and user.get("id") == GITHUB_ACTIONS_BOT_ID
        and user.get("type") == "Bot"
        and user.get("login") == GITHUB_ACTIONS_BOT_LOGIN
        and isinstance(comment.get("body"), str)
        and isinstance(comment.get("id"), int)
    )


def _newest(comments: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The newest comment by update time, later list position breaking ties."""
    best: tuple[datetime, int] | None = None
    pick: dict[str, Any] | None = None
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    for idx, c in enumerate(comments):
        key = (_parse_iso_utc(c.get("updated_at") or c.get("created_at")) or epoch, idx)
        if best is None or key >= best:
            best, pick = key, c
    return pick


def _find_sticky_comment(comments: list[dict[str, Any]]) -> dict[str, Any] | None:
    return _newest([c for c in comments if _is_gate_bot(c) and STICKY_MARKER in c["body"]])


def _find_queued_comment(comments: list[dict[str, Any]]) -> dict[str, Any] | None:
    return _newest(
        [c for c in comments if _is_gate_bot(c) and c["body"].startswith(QUEUED_MARKER) and STICKY_MARKER not in c["body"]]
    )


def run_queued_comment(api: GitHubAPI, pr_number: int, comments_total: int | None = None) -> str:
    """Post or edit the single queued comment on a pull request the push bound refused."""
    existing = _find_queued_comment(api.list_issue_comments(pr_number, comments_total))
    if existing is None:
        api.create_comment(pr_number, QUEUED_BODY)
        return "created"
    if existing["body"] != QUEUED_BODY:
        api.update_comment(existing["id"], QUEUED_BODY)
        return "updated"
    return "unchanged"


def run_queue_job(api: GitHubAPI, pr_number: int, refused: bool, comments_total: int | None = None) -> bool:
    """After a gate run or a refused push: label and comment the held PR, then start the sweep. True if it dispatched.

    The label goes first. If that call fails, the job warns and returns without reading comments or starting the sweep,
    so a missing label costs one call per refused push and the sweep's own schedule picks the PR up. A comment call that
    fails after the label call succeeded warns and still starts the sweep; the label then skips later refusals."""
    changed = True
    if refused:
        try:
            api.add_labels(pr_number, [QUEUED_LABEL])
        except GateError as exc:
            print(f"::warning::PR #{pr_number}: could not add the gate-queued label: {exc}", file=sys.stderr)
            return False
        try:
            changed = run_queued_comment(api, pr_number, comments_total) != "unchanged"
        except GateError as exc:
            print(f"::warning::PR #{pr_number}: could not post or edit the queued comment: {exc}", file=sys.stderr)
    if refused and not changed:
        return False
    api.dispatch_sweep("main")
    return True


def run_preflight(
    api: GitHubAPI,
    pr_number: int,
    comment_id: int,
    *,
    owner_login: str | None = None,
    event_payload: dict[str, Any] | None = None,
) -> bool:
    """Fast stdlib-only check on issue_comment before checking out or installing anything."""
    owner = owner_login or api.repo.split("/", 1)[0]
    rate_checked = False
    if isinstance(event_payload, dict):
        ev_comment = event_payload.get("comment")
        if isinstance(ev_comment, dict) and ev_comment.get("id") in (None, comment_id):
            ev_user = ev_comment.get("user") or {}
            if ev_user.get("type") == "Bot":
                return False
            ev_body = ev_comment.get("body")
            if not isinstance(ev_body, str) or not APPROVE_RE.fullmatch(ev_body.strip("\r\n")):
                return False
            ev_login = validate_login(ev_user.get("login"))
            if not ev_login or _is_ghost_user(ev_user):
                return False
            ev_assoc = ev_comment.get("author_association")
            if ev_login != owner and ev_assoc != "OWNER":
                rate_checked = True
                if _comment_rate_exceeded(api, ev_login):
                    print(
                        f"::warning::issue_comment trigger rate limit reached for {ev_login} "
                        f"({COMMENT_TRIGGER_MAX_PER_ACTOR_PER_HOUR}/{TRIGGER_RATE_WINDOW_HOURS}h); skipping approval gate",
                        file=sys.stderr,
                    )
                    return False

    pr = api.get_pr(pr_number)
    if pr.get("state") != "open" or pr.get("draft"):
        return False
    head_sha = (pr.get("head") or {}).get("sha")
    if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha):
        return False
    comment = api.get_comment(comment_id)
    ok, _ = parse_approval_comment(comment, head_sha)
    if not ok:
        return False
    c_user = comment.get("user") or {}
    c_login = validate_login(c_user.get("login"))
    if not c_login or _is_ghost_user(c_user):
        return False
    if not rate_checked and c_login != owner and comment.get("author_association") != "OWNER":
        if _comment_rate_exceeded(api, c_login):
            print(
                f"::warning::issue_comment trigger rate limit reached for {c_login} "
                f"({COMMENT_TRIGGER_MAX_PER_ACTOR_PER_HOUR}/{TRIGGER_RATE_WINDOW_HOURS}h); skipping approval gate",
                file=sys.stderr,
            )
            return False
    return True


def _stage_env(repo_root: Path) -> dict[str, str]:
    allowed_env_keys = (
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TMPDIR",
        "TEMP",
        "TMP",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
    )
    env = {k: os.environ[k] for k in allowed_env_keys if k in os.environ}
    src_dir = repo_root / "src"
    if src_dir.is_dir():
        env["PYTHONPATH"] = str(src_dir)
    return env


def _load_web_build_module(repo_root: Path) -> tuple[Any, Path]:
    """Load web/build.py cleanly without mutating sys.path; fall back to this script's checkout for minimal test repos."""
    build_root = repo_root if (repo_root / "web" / "build.py").is_file() else Path(__file__).resolve().parents[1]
    mod_path = build_root / "web" / "build.py"
    if mod_path.is_symlink() or not mod_path.is_file():
        raise FileNotFoundError(f"required site builder missing: {mod_path}")
    mod_key = hashlib.sha256(str(mod_path.resolve()).encode("utf-8")).hexdigest()[:12]
    mod_name = f"_a4b_gate_web_build_{mod_key}"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached, build_root
    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"unable to load {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod, build_root


def _run_site_build_dry_run(
    repo_root: Path,
    export_dir: Path,
    dist_dir: Path,
    release_dir: Path,
) -> None:
    """Dry-run web/build.py's static site builder on the staged export so build-only crashes fail the gate."""
    build_mod, build_root = _load_web_build_module(repo_root)
    meta_path = release_dir / "map_release_meta.json"
    build_mod.build_first_slice(
        export_dir,
        dist_dir,
        repo_root=build_root,
        papers_root=repo_root / "papers",
        map_release_meta=meta_path if meta_path.is_file() else None,
    )


def _stage_and_check_entry(
    repo_root: Path,
    classification: FileClassification,
    raw_blobs: dict[str, bytes],
) -> tuple[dict[str, Any] | None, list[str]]:
    """Run check-paper, check-data, check_path_leaks, and site export dry-run on staged main copy."""
    import yaml
    from a4b.normaliser import view_entry
    from a4b.paper_check_v02 import _NoAliasLoader
    from a4b.registry import Registry
    from a4b.site import claims_map, claims_map_input

    # Parse all folder YAML blobs with _NoAliasLoader and check depth <= 12
    docs: dict[str, Any] = {}
    repro_docs: dict[str, Any] = {}
    review_docs: dict[str, Any] = {}
    for rel, raw in sorted(raw_blobs.items()):
        try:
            doc = yaml.load(raw.decode("utf-8"), Loader=_NoAliasLoader)
        except Exception as exc:
            return None, [f"{rel}: YAML parse error ({type(exc).__name__}: {exc})"]
        if yaml_max_depth(doc) > MAX_YAML_DEPTH:
            return None, [f"{rel}: YAML nesting depth exceeds {MAX_YAML_DEPTH}"]
        if rel == "claims.yaml":
            hash_problem = _claims_hash_problem(raw)
            if hash_problem:
                return None, [hash_problem]
        if rel in ENTRY_FILES:
            docs[rel[:-5]] = doc
        elif rel == "data.yaml":
            docs["data"] = doc
        elif rel.startswith("reproductions/"):
            repro_docs[rel] = doc
        elif rel.startswith("reviews/"):
            review_docs[rel] = doc
    if repro_docs:
        docs["reproductions"] = repro_docs
    if review_docs:
        docs["reviews"] = review_docs

    paper_doc = docs.get("paper")
    if not isinstance(paper_doc, dict):
        return None, ["paper.yaml: must be a YAML mapping"]

    target_dir = repo_root / classification.folder
    backup_dir: Path | None = None
    main_invalid: set[str] = set()
    main_disputed: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="a4b_stage_") as stage_tmp:
        try:
            if target_dir.exists():
                from a4b.reviews import contributor_claim_agreement, review_tally
                from a4b.verification import resolve_papers_verification_statuses

                main_invalid_items: list[dict[str, str]] = []
                main_history: dict[Path, Any] = {}
                contributor_claim_agreement(
                    repo_root / "papers", only_dirs={target_dir.resolve()}, invalid_reviews=main_invalid_items,
                    history_cache=main_history,
                )
                review_tally(
                    repo_root / "papers", only_dirs={target_dir.resolve()}, invalid_reviews=main_invalid_items,
                    history_cache=main_history,
                )
                main_invalid = {item["path"] for item in main_invalid_items}
                if classification.kind == "edit":
                    main_statuses = resolve_papers_verification_statuses(
                        repo_root / "papers",
                        repo_root=repo_root,
                        only_dirs={target_dir.resolve()},
                        history_cache=main_history,
                    )
                    main_disputed = {qid for qid, st in main_statuses.items() if st == "disputed"}
                backup_dir = Path(stage_tmp) / "backup"
                shutil.copytree(target_dir, backup_dir)
                shutil.rmtree(target_dir)
            target_dir.mkdir(parents=True, exist_ok=True)
            for name in ENTRY_FILES:
                (target_dir / name).write_bytes(raw_blobs[name])

            env = _stage_env(repo_root)

            # 1. a4b check-paper --verify-licence --json (core-touching classes only; stage before data.yaml)
            cp_out: dict[str, Any] = {}
            if classification.kind in ("new", "new_with_data", "edit"):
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
                    return {"not_checked": True, "docs": docs}, [
                        f"not checked: check-paper timed out after {CHECK_PAPER_TIMEOUT_S}s"
                    ]

                try:
                    cp_out = json.loads(cp.stdout) if cp.stdout.strip() else {}
                except ValueError:
                    cp_out = {}

                if cp_out.get("result") == "not checked":
                    reason = cp_out.get("reason") or "the paper text could not be fetched"
                    return {"not_checked": True, "docs": docs}, [f"not checked: {reason}"]
                if cp.returncode != 0 or cp_out.get("result") != "passed":
                    errs = [f"{e.get('kind', 'ERR')}: {e.get('message', '')}" for e in (cp_out.get("errors") or [])]
                    if errs:
                        return None, errs
                    detail = ""
                    for stream in (cp.stderr or "", cp.stdout or ""):
                        lines = [ln.strip() for ln in stream.splitlines() if ln.strip()]
                        if lines:
                            detail = lines[-1][:300]
                            break
                    msg = f"check-paper failed with exit code {cp.returncode}"
                    if detail:
                        msg = f"{msg}: {detail}"
                    return None, [msg]
                if cp_out.get("text_source") != "fetched":
                    return None, [f"text_source must be 'fetched', got {cp_out.get('text_source')!r}"]
                if cp_out.get("identity") != "checked against the article's own identifiers":
                    return None, [f"paper identity was not verified: {cp_out.get('identity')!r}"]
                if cp_out.get("licence") not in ("checked against Europe PMC", "checked against the PMC mirror"):
                    return None, [f"paper licence was not verified: {cp_out.get('licence')!r}"]

            # Stage data.yaml, reproductions/*.yaml and reviews/*.yaml after check-paper
            if "data.yaml" in raw_blobs:
                (target_dir / "data.yaml").write_bytes(raw_blobs["data.yaml"])
            for rel, raw in sorted(raw_blobs.items()):
                if rel.startswith(("reproductions/", "reviews/")):
                    dest = target_dir / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(raw)

            # 2. a4b check-data [--verify-sources] --json whenever data.yaml is present
            cd_out: dict[str, Any] = {}
            if "data.yaml" in raw_blobs:
                verify_sources = classification.kind in ("new_with_data", "data_add", "data_edit")
                cd_cmd = [sys.executable, "-I", "-m", "a4b.cli", "check-data", str(target_dir)]
                if verify_sources:
                    cd_cmd.append("--verify-sources")
                cd_cmd.append("--json")
                try:
                    cd = subprocess.run(
                        cd_cmd,
                        capture_output=True,
                        text=True,
                        timeout=CHECK_PAPER_TIMEOUT_S,
                        env=env,
                        cwd=str(repo_root),
                    )
                except subprocess.TimeoutExpired:
                    return {"not_checked": True, "docs": docs}, [
                        f"not checked: check-data timed out after {CHECK_PAPER_TIMEOUT_S}s"
                    ]

                try:
                    cd_out = json.loads(cd.stdout) if cd.stdout.strip() else {}
                except ValueError:
                    cd_out = {}

                if cd_out.get("not_checked") is True:
                    reason = cd_out.get("reason") or "Europe PMC could not be reached for source verification"
                    return {"not_checked": True, "docs": docs, "check_paper": cp_out, "check_data": cd_out}, [f"not checked: {reason}"]
                if cd.returncode != 0 or cd_out.get("passed") is not True:
                    errs = [str(e) for e in (cd_out.get("errors") or [])]
                    if errs:
                        return None, errs
                    detail = ""
                    for stream in (cd.stderr or "", cd.stdout or ""):
                        lines = [ln.strip() for ln in stream.splitlines() if ln.strip()]
                        if lines:
                            detail = lines[-1][:300]
                            break
                    msg = f"check-data failed with exit code {cd.returncode}"
                    if detail:
                        msg = f"{msg}: {detail}"
                    return None, [msg]

            # 3. scripts/check_path_leaks.py on all PR-touched files (no tokens in env)
            if not classification.files_by_name:
                raise GateError("classification.files_by_name is unexpectedly empty for path leak scan")
            pr_rel_paths = sorted(classification.files_by_name)
            written_pr_paths = [target_dir / rel for rel in pr_rel_paths]
            leak_script = repo_root / "scripts" / "check_path_leaks.py"
            lp = subprocess.run(
                [sys.executable, "-I", str(leak_script), "--json", "--fail-on-unlisted-skips", *(str(p) for p in written_pr_paths)],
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
            if (
                lp.returncode != 0
                or lp_out.get("scanned_count") != len(written_pr_paths)
                or lp_out.get("skipped_count") != 0
                or lp_out.get("hits")
            ):
                return None, [
                    f"path leak guard failed (rc={lp.returncode}, scanned={lp_out.get('scanned_count')}, "
                    f"skipped={lp_out.get('skipped_count')}, hits={len(lp_out.get('hits') or [])})"
                ]

            # 4. Dry-run site export: view_entry + claims_map + SQLite map release build
            export_invalid: list[dict[str, str]] = []

            def _run_site_export_dry_run() -> None:
                reg = Registry.load(repo_root)
                view_entry(target_dir, reg=reg, repo_root=repo_root)
                rows, years, left_out = claims_map_input(repo_root / "papers", reg)
                claims_map(rows, years, left_out, reg)
                from a4b.compiler import materialize_open_core_views
                from a4b.diseases import VIEWS_REL, load_disease_curies, load_disease_folders
                from a4b.site import export_site_data

                views_dir = Path(stage_tmp) / "views"
                export_dir = Path(stage_tmp) / "export"
                release_dir = Path(stage_tmp) / "release"
                dist_dir = Path(stage_tmp) / "dist"
                materialize_open_core_views(
                    [repo_root / VIEWS_REL / folder for folder in load_disease_folders(repo_root)], views_dir
                )
                allow_untracked = (
                    {(target_dir / rel).resolve() for rel in classification.files_by_name}
                    if classification.kind == "review_add"
                    else None
                )
                export_summary = export_site_data(
                    load_disease_curies(repo_root),
                    repo_root / "papers",
                    views_dir,
                    export_dir,
                    reg=reg,
                    release_dir=release_dir,
                    repo_root=repo_root,
                    only_dirs={target_dir.resolve()},
                    allow_untracked_reviews=allow_untracked,
                )
                _run_site_build_dry_run(repo_root, export_dir, dist_dir, release_dir)
                invalid = (export_summary.get("invalid_reviews") if isinstance(export_summary, dict) else None) or []
                export_invalid[:] = invalid

            if threading.current_thread() is threading.main_thread() and hasattr(signal, "setitimer"):
                class _SiteExportTimeout(BaseException):
                    pass

                prev_handler = signal.getsignal(signal.SIGALRM)

                def _on_site_export_alarm(_signum: int, _frame: Any) -> None:
                    raise _SiteExportTimeout()

                signal.signal(signal.SIGALRM, _on_site_export_alarm)
                signal.setitimer(signal.ITIMER_REAL, float(SITE_EXPORT_TIMEOUT_S))
                try:
                    _run_site_export_dry_run()
                except _SiteExportTimeout:
                    return {"not_checked": True, "docs": docs}, [
                        f"not checked: site export dry-run timed out after {SITE_EXPORT_TIMEOUT_S}s"
                    ]
                except Exception as exc:
                    return None, [f"site export dry-run failed ({type(exc).__name__}: {exc})"]
                finally:
                    signal.setitimer(signal.ITIMER_REAL, 0.0)
                    signal.signal(signal.SIGALRM, prev_handler)
            else:
                worker_err: list[Exception] = []

                def _worker() -> None:
                    try:
                        _run_site_export_dry_run()
                    except Exception as exc:
                        worker_err.append(exc)

                t = threading.Thread(target=_worker, daemon=True)
                t.start()
                t.join(timeout=float(SITE_EXPORT_TIMEOUT_S))
                if t.is_alive():
                    return {"not_checked": True, "docs": docs}, [
                        f"not checked: site export dry-run timed out after {SITE_EXPORT_TIMEOUT_S}s"
                    ]
                if worker_err:
                    exc = worker_err[0]
                    return None, [f"site export dry-run failed ({type(exc).__name__}: {exc})"]

            new_invalid = [item for item in export_invalid if item["path"] not in main_invalid]
            if new_invalid:
                return None, [f"{Path(item['path']).name}: {item['reason']}" for item in new_invalid]
            existing_invalid = [
                f"{Path(item['path']).name}: {item['reason']}" for item in export_invalid if item["path"] in main_invalid
            ]

            if main_disputed:
                from a4b.verification import resolve_papers_verification_statuses

                # Fresh history_cache: main_history predates the staged claims.yaml edit and would miss newly stale reviews.
                staged_statuses = resolve_papers_verification_statuses(
                    repo_root / "papers",
                    repo_root=repo_root,
                    only_dirs={target_dir.resolve()},
                )
                cleared = sorted(qid for qid in main_disputed if staged_statuses.get(qid) != "disputed")
                if cleared:
                    return None, [
                        f"edit would clear disputed status on {', '.join(cleared)}; "
                        "keep the disputed claim id — a dispute stays until a reader re-reviews"
                    ]

            return {
                "docs": docs, "check_paper": cp_out, "check_data": cd_out,
                "existing_invalid_reviews": existing_invalid,
            }, []
        finally:
            if target_dir.exists():
                shutil.rmtree(target_dir)
            if backup_dir is not None and backup_dir.exists():
                shutil.copytree(backup_dir, target_dir)


def _is_approver(comment: dict[str, Any], owner: str, expected_contributor_id: int | None) -> bool:
    c_user = comment.get("user") or {}
    c_id = c_user.get("id")
    c_login = c_user.get("login")
    is_owner = (isinstance(c_login, str) and c_login == owner) or comment.get("author_association") == "OWNER"
    is_orig = expected_contributor_id is not None and not _is_ghost_user(c_user) and c_id == expected_contributor_id
    return bool(is_orig or is_owner)


def _check_data_provenance_matches_author(
    paper_id: Any,
    contributor: Any,
    contributor_id: Any,
    *,
    label: str,
    expected_pmcid: str,
    author_login: str,
    author_id: int,
) -> list[str]:
    problems: list[str] = []
    if paper_id != expected_pmcid:
        problems.append(f"{label} paper_id {paper_id!r} must equal {expected_pmcid!r}")
    if not isinstance(contributor, str) or contributor.lower() != author_login.lower():
        problems.append(
            f"{label} provenance.contributor {contributor!r} must equal pull request author {author_login!r}"
        )
    if isinstance(contributor_id, bool) or contributor_id != author_id:
        problems.append(
            f"{label} provenance.contributor_id {contributor_id!r} must equal pull request author id {author_id}"
        )
    return problems


def _self_reproduction_reason(
    author_login: str,
    author_id: int,
    data_owner_id: int | None,
    main_data_contributor: Any,
    main_data_contributor_id: Any,
) -> str | None:
    if data_owner_id is not None and author_id == data_owner_id:
        return f"self-reproduction refused: contributor id {author_id} matches data.yaml owner"
    if not isinstance(main_data_contributor_id, bool) and main_data_contributor_id is not None and author_id == main_data_contributor_id:
        return f"self-reproduction refused: contributor id {author_id} matches data.yaml provenance.contributor_id"
    if isinstance(main_data_contributor, str) and author_login.lower() == main_data_contributor.lower():
        return f"self-reproduction refused: contributor {author_login!r} matches data.yaml provenance.contributor"
    return None


def _main_data_is_replaceable_junk(repo_root: Path, folder: str) -> bool:
    src_dir = str(repo_root / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    from a4b.data_tables import check_data_entry

    schema_root = repo_root if (repo_root / "schema" / "data_v0.1").is_dir() else None
    res = check_data_entry(repo_root / folder, repo_root=schema_root)
    return any(
        isinstance(st, dict) and st.get("replaceable_junk") is True
        for st in (res.get("verification_status") or {}).values()
    )


def count_receipts_by_id(repo_root: Path, holder_id: int) -> int:
    """Count reproductions/*.yaml files added to main in the last day whose contributor_id is `holder_id`."""
    proc = _git(
        repo_root, "log", f"--since={DATA_RECEIPT_WINDOW_HOURS} hours ago", "--diff-filter=A", "--name-only",
        "--format=@%H", "--", "papers",
    )
    commit = ""
    receipts: list[tuple[str, str]] = []
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        if line.startswith("@") and SHA_RE.fullmatch(line[1:]):
            commit = line[1:]
        elif commit and REPRO_PATH_RE.fullmatch(line):
            receipts.append((commit, line))
    if len(receipts) > MAX_RECEIPTS_SCANNED:
        raise GateError(f"{len(receipts)} receipts were added to main in {DATA_RECEIPT_WINDOW_HOURS} h; too many to count")
    count = 0
    for commit, rel in receipts:
        blob = _git(repo_root, "show", f"{commit}:{rel}").stdout.decode("utf-8")
        if extract_data_provenance_stdlib(blob)["contributor_id"] == holder_id:
            count += 1
    return count


def _receipt_cap_problem(repo_root: Path, holder_id: int) -> str | None:
    if count_receipts_by_id(repo_root, holder_id) >= DATA_RECEIPT_CAP_PER_DAY:
        return (
            f"reproduction cap reached: contributor id {holder_id} already has {DATA_RECEIPT_CAP_PER_DAY} "
            f"receipts merged in the last {DATA_RECEIPT_WINDOW_HOURS} h"
        )
    return None


def _top_level_scalar(raw_text: str, key: str) -> str | None:
    """The first column-0 `key: value` scalar of a YAML file with quotes and a trailing comment removed."""
    pat = re.compile(rf"^{re.escape(key)}:[ \t]*(.*)$")
    for line in raw_text.split("\n"):
        if len(line) > MAX_PAPER_YAML_LINE_CHARS:
            continue
        m = pat.match(line)
        if not m:
            continue
        rest = m.group(1).split("#", 1)[0].strip(" \t")
        if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in ("'", '"'):
            rest = rest[1:-1].strip(" \t")
        if "'" in rest or '"' in rest:
            return None
        return rest or None
    return None


def extract_review_identity_stdlib(raw_text: str) -> dict[str, Any]:
    """paper_id, provenance.reviewer, provenance.reviewer_id, claims_sha256 and claims_content_sha256 of a review file, stdlib only."""
    ident = extract_data_provenance_stdlib(raw_text, name_key="reviewer", id_key="reviewer_id", skip_blocks=("verdicts",))
    return {
        "paper_id": ident["paper_id"],
        "reviewer": ident["contributor"],
        "reviewer_id": ident["contributor_id"],
        "claims_sha256": _top_level_scalar(raw_text, "claims_sha256"),
        "claims_content_sha256": _top_level_scalar(raw_text, "claims_content_sha256"),
    }


def _review_identity_problems(
    raw_text: str, *, label: str, pmcid: str, author_login: str, author_id: int, claims_raw: bytes,
) -> list[str]:
    """Check a review's identity fields against the pull request event, never the other way round."""
    try:
        ident = extract_review_identity_stdlib(raw_text)
    except GateError as exc:
        return [f"{label} stdlib parser refused YAML: {exc}"]
    problems: list[str] = []
    if ident["paper_id"] != pmcid:
        problems.append(f"{label} paper_id {ident['paper_id']!r} must equal {pmcid!r}")
    reviewer = ident["reviewer"]
    if not isinstance(reviewer, str) or reviewer.lower() != author_login.lower():
        problems.append(f"{label} provenance.reviewer {reviewer!r} must equal pull request author {author_login!r}")
    if ident["reviewer_id"] != author_id:
        problems.append(
            f"{label} provenance.reviewer_id {ident['reviewer_id']!r} must equal pull request author id {author_id}"
        )
    if not (isinstance(ident["claims_sha256"], str) and _HEX64_RE.match(ident["claims_sha256"])):
        problems.append(f"{label} claims_sha256 must be 64 lowercase hex characters")
    try:
        content = _main_content_sha(claims_raw)
    except GateError as exc:
        problems.append(f"{label} cannot check claims_content_sha256: {exc}")
    else:
        if ident["claims_content_sha256"] != content:
            problems.append(
                f"{label} claims_content_sha256 does not match the content of the claims.yaml on main; "
                "run a4b review-template again and redo the review"
            )
    return problems


def _cross_check_review_identity(raw_bytes: bytes, parsed_doc: Any, *, label: str) -> list[str]:
    """Fail closed if PyYAML (_NoAliasLoader) and the stdlib parser disagree on a review's identity fields."""
    if not isinstance(parsed_doc, dict):
        return [f"{label} must be a YAML mapping"]
    prov = parsed_doc.get("provenance")
    if not isinstance(prov, dict):
        return [f"{label} must contain a provenance mapping"]
    py = {
        "paper_id": parsed_doc.get("paper_id"),
        "reviewer": prov.get("reviewer"),
        "reviewer_id": prov.get("reviewer_id"),
        "claims_sha256": parsed_doc.get("claims_sha256"),
        "claims_content_sha256": parsed_doc.get("claims_content_sha256"),
    }
    for key, want in (
        ("paper_id", str), ("reviewer", str), ("reviewer_id", int), ("claims_sha256", str), ("claims_content_sha256", str),
    ):
        if type(py[key]) is not want:
            return [f"{label} {key} must be a {want.__name__}, got {type(py[key]).__name__}"]
    try:
        std = extract_review_identity_stdlib(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, GateError) as exc:
        return [f"{label} stdlib parser refused YAML: {exc}"]
    if std != py:
        return [f"{label} identity parser mismatch between PyYAML and stdlib parser (PyYAML={py!r}, stdlib={std!r})"]
    return []


def _review_main_side(
    api: GitHubAPI, repo_root: Path, cls: FileClassification, author_login: str, author_id: int, *, amend: bool = False,
) -> tuple[str, list[str], int | None]:
    """Rules that read main: access status, no self-review, one review per account. Returns (ok|flag|fail, reasons, paper contributor id).

    With `amend`, no review file is added, so the slot, file cap, one-review-per-account and collision rules are skipped."""
    folder_dir = repo_root / cls.folder
    paper_text = (folder_dir / "paper.yaml").read_text(encoding="utf-8", errors="replace")
    fails: list[str] = []
    flags: list[str] = []

    access = _top_level_scalar(paper_text, "access_status")
    if access != "open_access_reuse":
        flags.append(f"access_status is {access!r}; a review stores quotes, so only open_access_reuse papers take reviews")

    contributor = extract_paper_ids_regex(paper_text).get("contributor")
    if not contributor:
        fails.append(f"{cls.folder}/paper.yaml names no provenance.contributor")
    elif contributor.lower() == author_login.lower():
        fails.append(f"self-review refused: {author_login!r} is the paper's contributor")

    owner_id = lookup_original_contributor_id(api, repo_root, cls.folder)
    if owner_id is None:
        flags.append("the account that added this paper could not be identified, so self-review cannot be ruled out; owner review")
    elif owner_id == author_id:
        fails.append(f"self-review refused: contributor id {author_id} added this paper")

    data_path = folder_dir / "data.yaml"
    if data_path.is_symlink():
        fails.append(f"{cls.folder}/data.yaml must be a regular file")
    elif data_path.exists() and not data_path.is_file():
        fails.append(f"{cls.folder}/data.yaml must be a regular file")
    elif data_path.exists():
        try:
            d_prov = extract_data_provenance_stdlib(data_path.read_text(encoding="utf-8"))
        except (GateError, UnicodeDecodeError) as exc:
            fails.append(f"main {cls.folder}/data.yaml cannot be read: {exc}")
        else:
            if d_prov["contributor_id"] == author_id:
                fails.append(f"self-review refused: contributor id {author_id} matches data.yaml provenance.contributor_id")
            if isinstance(d_prov["contributor"], str) and d_prov["contributor"].lower() == author_login.lower():
                fails.append(f"self-review refused: {author_login!r} matches data.yaml provenance.contributor")

    review_dir = folder_dir / "reviews"
    if review_dir.is_symlink() or (review_dir.exists() and not review_dir.is_dir()):
        fails.append("reviews on main must be a regular directory")
    elif review_dir.is_dir() and not amend:
        existing = sorted(p for p in review_dir.iterdir() if p.name.endswith(".yaml"))
        if len(existing) >= REVIEW_MAX_FILES:
            fails.append(f"{cls.folder}/reviews already has {len(existing)} review files; no paper takes more than {REVIEW_MAX_FILES}")
        fresh = _fresh_review_count(folder_dir)
        if fresh >= REVIEW_SLOTS:
            fails.append(f"{cls.folder}/reviews already has {fresh} reviews of the current claims; all {REVIEW_SLOTS} review slots are taken")
        for path in existing:
            rel = f"reviews/{path.name}"
            if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_REVIEW_YAML_BYTES:
                fails.append(f"main {cls.folder}/{rel} must be a regular file of at most {MAX_REVIEW_YAML_BYTES} bytes")
                continue
            try:
                ident = extract_review_identity_stdlib(path.read_text(encoding="utf-8"))
            except (GateError, UnicodeDecodeError) as exc:
                fails.append(f"main {cls.folder}/{rel} cannot be read: {exc}")
                continue
            if ident["reviewer_id"] == author_id or (
                isinstance(ident["reviewer"], str) and ident["reviewer"].lower() == author_login.lower()
            ):
                fails.append(f"one review per account: {rel} was already added by this account")
                continue
            adder_id = lookup_original_contributor_id(api, repo_root, f"{cls.folder}/{rel}")
            if adder_id == author_id:
                fails.append(f"one review per account: {rel} was already added by contributor id {author_id}")
            elif adder_id is None:
                flags.append(f"the account that added {rel} could not be identified; owner review")

    if fails:
        return "fail", fails, owner_id
    if flags:
        return "flag", flags, owner_id
    return "ok", [], owner_id


_REVIEW_RAW_CHANGE_RE = re.compile(r":[0-7]{6} [0-7]{6} ([0-9a-f]{40,64}) ([0-9a-f]{40,64}) (A|M|D|T|R\d+)")


def _parse_review_changes_raw(raw_stdout: bytes, *, label: str) -> list[tuple[str, str, str, str, bool, str, str]]:
    """Parse `git log --first-parent -m -M --no-abbrev --raw -z --format=@%H %P` stdout; raise GateError on unparsable records."""
    parts = raw_stdout.decode("utf-8", errors="replace").split("\0")
    if parts and parts[-1] == "":
        parts.pop()
    changes: list[tuple[str, str, str, str, bool, str, str]] = []
    commit, merge = "", False
    i = 0
    while i < len(parts):
        tok = parts[i]
        if tok.startswith("@"):
            header = tok[1:].rstrip()
            if not re.fullmatch(r"[0-9a-f]{40,64}(?: [0-9a-f]{40,64})*", header):
                raise GateError(f"unexpected git log commit header while counting {label}: {tok[:120]!r}")
            commit, _, parents = header.partition(" ")
            merge = len(parents.split()) > 1
            i += 1
            continue
        meta = tok[1:] if tok.startswith("\n") else tok
        match = _REVIEW_RAW_CHANGE_RE.fullmatch(meta)
        if not match or not commit:
            raise GateError(f"unexpected git log entry while counting {label}: {tok[:120]!r}")
        old_oid, new_oid, status = match.groups()
        if status.startswith("R"):
            if i + 2 >= len(parts):
                raise GateError(f"truncated git log rename entry while counting {label}: {tok[:120]!r}")
            old_path, new_path = parts[i + 1], parts[i + 2]
            changes.append((commit, status, new_path, old_path, merge, old_oid, new_oid))
            i += 3
        else:
            if i + 1 >= len(parts):
                raise GateError(f"truncated git log path entry while counting {label}: {tok[:120]!r}")
            path = parts[i + 1]
            changes.append((commit, status, path, "", merge, old_oid, new_oid))
            i += 2
    return changes


def _review_amendment_count(repo_root: Path, rel_path: str, merges: list[str] | None = None) -> int:
    """How many commits on main's first-parent line changed the review file now at `rel_path` after it was added: a squash
    commit counts once and a merge commit counts once however many commits its branch held. The file is followed back
    across exact moves (R100), same-filename edited moves (R<100, which also count as a modification), cross-folder
    copy-then-delete or delete-then-readd of the same blob, and a deletion and re-add at the same path keeps earlier
    changes. This is the walk and the rule of a4b.reviews.review_file_changes and trace_review_files, which find the
    first filing that scores the review; the gate keeps its own copy (merge runs with the standard library only) and a
    test holds the two equal. With `merges` given, each merge commit (two or more parents) among the changes followed for
    the file (A, M and R*) is appended to it: a merge on main's line can hide changes from this count. Anything from a
    pull request is never read."""
    shallow = _git(repo_root, "rev-parse", "--is-shallow-repository", check=False)
    if shallow.returncode == 0 and shallow.stdout.decode("ascii", errors="replace").strip() == "true":
        raise GateError("main history unavailable (shallow checkout), so the amendments of a review cannot be counted")
    proc = _git(
        repo_root, "log", "--first-parent", "-m", "-M", "--no-abbrev", "--raw", "-z", "--format=@%H %P", "HEAD", "--",
        ":(top,glob)**/reviews/*.yaml", check=False,
    )
    if proc.returncode != 0:
        raise GateError(f"git log failed while counting the amendments of {rel_path}: {proc.stderr.decode('utf-8', errors='replace').strip()[:300]}")
    changes = _parse_review_changes_raw(proc.stdout, label=rel_path)
    deletes_by_oid: dict[str, list[tuple[int, str]]] = {}
    for idx, (_, status, p, old, _, old_oid, _) in enumerate(changes):
        if status == "D" and old_oid:
            deletes_by_oid.setdefault(old_oid, []).append((idx, p))
        elif status.startswith("R") and status != "R100" and old_oid and old.rsplit("/", 1)[-1] != p.rsplit("/", 1)[-1]:
            deletes_by_oid.setdefault(old_oid, []).append((idx, old))
    consumed: set[int] = set()
    path, count = rel_path, 0
    for idx, (commit, status, p, old, merge, _, new_oid) in enumerate(changes):
        if p != path:
            continue
        if merge and status != "D" and merges is not None:
            merges.append(commit)
        if status == "R100":
            path = old
        elif status.startswith("R"):
            if old.rsplit("/", 1)[-1] == p.rsplit("/", 1)[-1]:
                path = old
                count += 1
            else:
                candidates = [
                    (d_idx, d_path)
                    for d_idx, d_path in deletes_by_oid.get(new_oid, ())
                    if d_idx not in consumed and d_path != p
                ]
                if candidates:
                    d_idx, d_path = min(candidates, key=lambda item: (abs(item[0] - idx), item[0]))
                    consumed.add(d_idx)
                    path = d_path
        elif status == "A":
            candidates = [
                (d_idx, d_path)
                for d_idx, d_path in deletes_by_oid.get(new_oid, ())
                if d_idx not in consumed and d_path != p
            ]
            if candidates:
                d_idx, d_path = min(candidates, key=lambda item: (abs(item[0] - idx), item[0]))
                consumed.add(d_idx)
                path = d_path
        elif status == "M":
            count += 1
    return count


def _amendment_main_side(repo_root: Path, cls: FileClassification, author_id: int) -> tuple[str, list[str]]:
    """Review amendment rules that read only main: same reviewer, the REVIEW_AUTO_MERGE switch, no merge commit in the
    review's history, the amendment limit and freshness. Returns (ok|flag|fail, reasons), checked in that order."""
    review_rel = next(iter(cls.files_by_name))
    review_path = repo_root / cls.folder / review_rel
    try:
        if review_path.stat().st_size > MAX_REVIEW_YAML_BYTES:
            return "fail", [f"main {cls.folder}/{review_rel} is larger than {MAX_REVIEW_YAML_BYTES} bytes"]
        ident = extract_review_identity_stdlib(review_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, GateError) as exc:
        return "fail", [f"main {cls.folder}/{review_rel} cannot be read: {exc}"]
    if ident["reviewer_id"] != author_id:
        return "fail", [f"only the reviewer may amend a review: {review_rel} was filed by another account"]
    if not REVIEW_AUTO_MERGE:
        return "flag", ["claim reviews need owner review"]
    merges: list[str] = []
    count = _review_amendment_count(repo_root, f"{cls.folder}/{review_rel}", merges)
    if merges:
        return "fail", [
            f"the history of {review_rel} on main holds a merge commit ({merges[0][:12]}), so its amendments cannot be "
            "counted; the owner must look"
        ]
    if count >= REVIEW_MAX_AMENDMENTS:
        return "fail", [
            f"{review_rel} has already been amended {count} times; a review takes at most {REVIEW_MAX_AMENDMENTS} amendments"
        ]
    try:
        claims_raw = (repo_root / cls.folder / "claims.yaml").read_bytes()
        content = _main_content_sha(claims_raw)
    except (OSError, GateError) as exc:
        return "fail", [f"claims.yaml on main cannot be hashed ({exc})"]
    if ident["claims_sha256"] != hashlib.sha256(claims_raw).hexdigest() or ident["claims_content_sha256"] != content:
        return "fail", [
            "the entry changed after the review: this review is of an older version of the claims, so it cannot be amended; "
            "file a new review if a slot is free"
        ]
    return "ok", []


def _amendment_identity_problems(old_text: str, new_text: str, *, label: str, pmcid: str, author_id: int) -> list[str]:
    """What a review amendment may not change: the file's schema version, paper, both claims hashes and the reviewer."""
    try:
        old, new = extract_review_identity_stdlib(old_text), extract_review_identity_stdlib(new_text)
    except GateError as exc:
        return [f"{label} stdlib parser refused YAML: {exc}"]
    problems: list[str] = []
    if new["reviewer_id"] != author_id:
        problems.append(f"only the reviewer may amend a review: {label} provenance.reviewer_id {new['reviewer_id']!r} is not the pull request author id {author_id}")
    if new["paper_id"] != pmcid:
        problems.append(f"{label} paper_id {new['paper_id']!r} must equal {pmcid!r}")
    for key in ("paper_id", "reviewer", "reviewer_id", "claims_sha256", "claims_content_sha256"):
        if new[key] != old[key]:
            problems.append(f"an amendment cannot change {key}: {label} has {new[key]!r}, the landed review has {old[key]!r}")
    old_schema, new_schema = _top_level_scalar(old_text, "schema_version"), _top_level_scalar(new_text, "schema_version")
    if new_schema != old_schema:
        problems.append(f"an amendment cannot change schema_version: {label} has {new_schema!r}, the landed review has {old_schema!r}")
    return problems


def _amendment_content_problems(
    cls: FileClassification, raw_blobs: dict[str, bytes], repo_root: Path, author_id: int, bound_id: int | None,
) -> tuple[list[str], bool]:
    """Parse the amended review safely, hold it to the landed one, then run every check a new review passes."""
    import yaml
    from a4b.paper_check_v02 import _NoAliasLoader

    review_rel = next(iter(cls.files_by_name))
    raw = raw_blobs[review_rel]
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=_NoAliasLoader)
        old_text = (repo_root / cls.folder / review_rel).read_text(encoding="utf-8")
        old_doc = yaml.load(old_text, Loader=_NoAliasLoader)
    except Exception as exc:
        return [f"{review_rel}: YAML parse error ({type(exc).__name__}: {exc})"], False
    if yaml_max_depth(doc) > MAX_YAML_DEPTH:
        return [f"{review_rel}: YAML nesting depth exceeds {MAX_YAML_DEPTH}"], False
    problems = _cross_check_review_identity(raw, doc, label=review_rel)
    if problems:
        return problems, False
    problems = _amendment_identity_problems(old_text, raw.decode("utf-8"), label=review_rel, pmcid=cls.pmcid, author_id=author_id)
    claims_raw = raw_blobs["claims.yaml"]
    try:
        content = _main_content_sha(claims_raw)
    except GateError as exc:
        problems.append(f"cannot check the claims hashes: {exc}")
    else:
        if doc["claims_sha256"] != hashlib.sha256(claims_raw).hexdigest() or doc["claims_content_sha256"] != content:
            problems.append("the entry changed after the review: the claims hashes no longer match the claims.yaml on main")

    def claim_ids(d: Any) -> set[str] | None:
        verdicts = d.get("verdicts") if isinstance(d, dict) else None
        if not isinstance(verdicts, list) or not all(isinstance(v, dict) and isinstance(v.get("claim_id"), str) for v in verdicts):
            return None
        return {v["claim_id"] for v in verdicts}

    new_ids, old_ids = claim_ids(doc), claim_ids(old_doc)
    if new_ids is None:
        problems.append(f"{review_rel}: verdicts must be a list of mappings that each name a claim_id")
    elif old_ids is not None and new_ids != old_ids:
        problems.append(
            f"an amendment cannot change the set of claim ids: added {sorted(new_ids - old_ids)}, removed {sorted(old_ids - new_ids)}"
        )
    if problems:
        return problems, False
    return _check_review_on_staged_copy(cls, raw_blobs, bound_id)


def _check_review_on_staged_copy(
    cls: FileClassification, raw_blobs: dict[str, bytes], contributor_id: int | None,
) -> tuple[list[str], bool]:
    """Run check_review with quote verification on a copy of main's folder plus the new review. Returns (problems, not_checked)."""
    from a4b.paper_text import NoFullText, PaperTextError
    from a4b.reviews import check_review

    review_rel = next(iter(cls.files_by_name))
    with tempfile.TemporaryDirectory(prefix="a4b_review_") as tmp:
        folder = Path(tmp) / "papers" / cls.shard / cls.pmcid
        for rel, raw in raw_blobs.items():
            dest = folder / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
        try:
            problems = check_review(folder, folder / review_rel, contributor_id=contributor_id, verify_quotes=True)
        except NoFullText as exc:
            return [f"No full text is available for {cls.pmcid} (PMC mirror or Europe PMC), so the quotes cannot be verified: {exc}"], False
        except PaperTextError as exc:
            return [f"not checked: quotes could not be verified ({exc})"], True
    return problems, False


def _review_content_problems(
    cls: FileClassification, raw_blobs: dict[str, bytes], author_login: str, author_id: int, bound_id: int | None,
) -> tuple[list[str], bool]:
    """Parse the review safely, bind its identity to the event, then run check_review. Returns (problems, not_checked)."""
    import yaml
    from a4b.paper_check_v02 import _NoAliasLoader

    review_rel = next(iter(cls.files_by_name))
    raw = raw_blobs[review_rel]
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=_NoAliasLoader)
    except Exception as exc:
        return [f"{review_rel}: YAML parse error ({type(exc).__name__}: {exc})"], False
    if yaml_max_depth(doc) > MAX_YAML_DEPTH:
        return [f"{review_rel}: YAML nesting depth exceeds {MAX_YAML_DEPTH}"], False
    problems = _cross_check_review_identity(raw, doc, label=review_rel)
    problems += _review_identity_problems(
        raw.decode("utf-8"), label=review_rel, pmcid=cls.pmcid, author_login=author_login,
        author_id=author_id, claims_raw=raw_blobs["claims.yaml"],
    )
    if problems:
        return problems, False
    return _check_review_on_staged_copy(cls, raw_blobs, bound_id)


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

    body_hash = compute_body_hash(pr.get("body"))
    checked_claims: list[str] = []

    def result(
        verdict: str, pmcid: str, reasons: list[str], mode: str = "entry", **extra: Any
    ) -> dict[str, str]:
        summary = {"verdict": verdict, "mode": mode, "pmcid": pmcid, "reasons": reasons, "body_hash": body_hash, **extra}
        out = {
            "verdict": verdict,
            "checked_sha": head_sha,
            "pmcid": pmcid,
            "summary_b64": encode_summary(summary),
        }
        if checked_claims:
            out["claims_hash"] = checked_claims[0]
        return out

    base_ref = (pr.get("base") or {}).get("ref")
    if base_ref != "main":
        return result("fail", "", [f"pull request base branch is {base_ref!r}, must be 'main'"])

    user = pr.get("user") or {}
    author_login = validate_login(user.get("login"))
    author_id = user.get("id")
    if not author_login or not isinstance(author_id, int) or isinstance(author_id, bool) or _is_ghost_user(user):
        return result("fail", "", ["pull request author login or numeric id is invalid"])

    owner = owner_login or api.repo.split("/", 1)[0]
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

    is_suggestion = False
    approved_by_comment = False
    original_contributor_id: int | None = None
    main_contributor: str | None = None
    data_owner_id: int | None = None
    is_own_data_edit = False
    main_data_doc: Any = None
    main_data_xcheck_errs: list[str] = []

    if cls.kind == "edit":
        original_contributor_id = lookup_original_contributor_id(api, repo_root, cls.folder)
        main_paper_text = (repo_root / cls.folder / "paper.yaml").read_text(encoding="utf-8", errors="replace")
        main_contributor = _extract_paper_ids_yaml_safe(main_paper_text, f"{cls.folder}/paper.yaml").get("contributor")
        if original_contributor_id is None or author_id != original_contributor_id:
            is_suggestion = True
            if event == "issue_comment" and approval_comment is not None:
                if not _is_approver(approval_comment, owner, original_contributor_id):
                    return None
                approved_by_comment = True
        elif event == "issue_comment":
            return None
    elif cls.kind == "data_edit":
        import yaml
        from a4b.paper_check_v02 import _NoAliasLoader

        main_data_bytes = (repo_root / cls.folder / "data.yaml").read_bytes()
        try:
            main_data_doc = yaml.load(main_data_bytes.decode("utf-8"), Loader=_NoAliasLoader)
        except Exception as exc:
            raise GateError(f"main {cls.folder}/data.yaml is invalid YAML: {exc}") from exc
        main_data_xcheck_errs = _cross_check_data_provenance(
            main_data_bytes, main_data_doc, label=f"{cls.folder}/data.yaml (main)"
        )
        main_d_prov = (main_data_doc.get("provenance") or {}) if isinstance(main_data_doc, dict) else {}
        main_d_uid = main_d_prov.get("contributor_id")
        data_owner_id = (
            main_d_uid
            if (not main_data_xcheck_errs and type(main_d_uid) is int and main_d_uid >= 1)
            else None
        )
        is_own_data_edit = data_owner_id is not None and author_id == data_owner_id
        if is_own_data_edit:
            if event == "issue_comment":
                return None
        elif event == "issue_comment" and approval_comment is not None:
            if not _is_approver(approval_comment, owner, data_owner_id):
                return None
            approved_by_comment = True
    elif event == "issue_comment":
        # new, new_with_data, data_add, reproduction_add, and review_add are never approved via issue_comment.
        return None

    if cls.kind == "data_add":
        paper_owner_id = lookup_original_contributor_id(api, repo_root, cls.folder)
        if paper_owner_id is None or author_id != paper_owner_id:
            return result(
                "flag", cls.pmcid,
                ["data.yaml may be added automatically only by the paper's contributor; owner review"],
                mode=cls.kind,
            )

    if cls.kind == "reproduction_add":
        repro_rel = next(iter(cls.files_by_name))
        repro_stem = Path(repro_rel).stem
        if repro_stem != author_login.lower():
            return result(
                "fail",
                cls.pmcid,
                [f"reproduction filename {repro_rel!r} must match pull request author {author_login.lower()!r}"],
                mode=cls.kind,
            )

    review_bound_id: int | None = None
    main_review_flags: list[str] = []
    if cls.kind == "review_add":
        review_rel = next(iter(cls.files_by_name))
        if Path(review_rel).stem != author_login.lower():
            return result(
                "fail",
                cls.pmcid,
                [f"review filename {review_rel!r} must match pull request author {author_login.lower()!r}"],
                mode=cls.kind,
            )
        main_verdict, main_reasons, review_bound_id = _review_main_side(api, repo_root, cls, author_login, author_id)
        if main_verdict == "fail":
            return result(main_verdict, cls.pmcid, main_reasons, mode=cls.kind)
        main_review_flags = main_reasons if main_verdict == "flag" else []

    if cls.kind == "review_amend":
        amend_verdict, amend_reasons = _amendment_main_side(repo_root, cls, author_id)
        if amend_verdict != "ok":
            return result(amend_verdict, cls.pmcid, amend_reasons, mode=cls.kind)
        main_verdict, main_reasons, review_bound_id = _review_main_side(
            api, repo_root, cls, author_login, author_id, amend=True,
        )
        if main_verdict == "fail":
            return result(main_verdict, cls.pmcid, main_reasons, mode=cls.kind)
        main_review_flags = main_reasons if main_verdict == "flag" else []

    clone_url = remote_url or f"https://github.com/{api.repo}.git"
    raw_blobs, fetch_problems = fetch_and_verify_blobs(
        clone_url, pr_number, head_sha, cls, repo_root, allow_local_remote=allow_local_remote,
    )
    if fetch_problems or raw_blobs is None:
        return result("fail", cls.pmcid, fetch_problems, mode=cls.kind)

    byte_problems: list[str] = []
    for rel, raw in sorted(raw_blobs.items()):
        byte_problems.extend(scan_raw_bytes(rel, raw))
    if byte_problems:
        return result("fail", cls.pmcid, byte_problems, mode=cls.kind)

    paper_text = raw_blobs["paper.yaml"].decode("utf-8")
    if cls.kind in ("new", "new_with_data", "edit"):
        line_problems = check_paper_yaml_line_lengths(paper_text)
        if line_problems:
            return result("fail", cls.pmcid, line_problems, mode=cls.kind)

    if cls.kind in ("new", "new_with_data", "edit") and "claims.yaml" in raw_blobs:
        hash_problem = _claims_hash_problem(raw_blobs["claims.yaml"])
        if hash_problem:
            return result("fail", cls.pmcid, [hash_problem], mode=cls.kind)

    if cls.kind in ("new", "new_with_data"):
        head_ids = extract_paper_ids_regex(paper_text)
        dup_problems = find_duplicate_ids_on_main(
            repo_root, cls.pmcid, head_ids.get("pmid"), head_ids.get("doi"), use_yaml=True,
        )
        if dup_problems:
            return result("fail", cls.pmcid, dup_problems, mode=cls.kind)

    if cls.kind == "review_add":
        review_problems, review_not_checked = _review_content_problems(
            cls, raw_blobs, author_login, author_id, review_bound_id
        )
        if review_problems:
            return result("fail", cls.pmcid, review_problems, mode=cls.kind, not_checked=review_not_checked)
        claims_blob = raw_blobs["claims.yaml"]
        checked_claims.append(f"{hashlib.sha256(claims_blob).hexdigest()}:{claims_content_sha256(claims_blob)}")

    if cls.kind == "review_amend":
        review_problems, review_not_checked = _amendment_content_problems(cls, raw_blobs, repo_root, author_id, review_bound_id)
        if review_problems:
            return result("fail", cls.pmcid, review_problems, mode=cls.kind, not_checked=review_not_checked)
        claims_blob = raw_blobs["claims.yaml"]
        checked_claims.append(f"{hashlib.sha256(claims_blob).hexdigest()}:{claims_content_sha256(claims_blob)}")

    runner = stage_runner or _stage_and_check_entry
    stage_out, stage_problems = runner(repo_root, cls, raw_blobs)
    if stage_problems:
        not_checked = bool(stage_out and stage_out.get("not_checked"))
        return result("fail", cls.pmcid, stage_problems, mode=cls.kind, not_checked=not_checked)

    for line in (stage_out or {}).get("existing_invalid_reviews") or []:
        print(f"note: review already invalid on main, not caused by this pull request: {line}", file=sys.stderr)
    docs = (stage_out or {}).get("docs") or {}
    paper_doc = docs.get("paper") or {}
    data_doc = docs.get("data") or {}
    repro_docs = docs.get("reproductions") or {}
    review_flag_reasons: list[str] = []

    if cls.kind in ("new", "new_with_data"):
        parsed_pmid = str(paper_doc.get("pmid")) if paper_doc.get("pmid") is not None else None
        parsed_doi = str(paper_doc.get("doi")) if paper_doc.get("doi") is not None else None
        parsed_dups = find_duplicate_ids_on_main(
            repo_root, cls.pmcid, parsed_pmid, parsed_doi, use_yaml=True,
        )
        if parsed_dups:
            return result("fail", cls.pmcid, parsed_dups, mode=cls.kind)

    meta_problems: list[str] = []
    if cls.kind in ("new", "new_with_data", "edit"):
        if paper_doc.get("schema_version") != "0.4":
            meta_problems.append(f"schema_version must be '0.4', got {paper_doc.get('schema_version')!r}")
        for doc_key in ("experiments", "claims"):
            sub_doc = docs.get(doc_key)
            if isinstance(sub_doc, dict) and sub_doc.get("schema_version") != "0.4":
                meta_problems.append(
                    f"{doc_key}.yaml schema_version must be '0.4', got {sub_doc.get('schema_version')!r} "
                    "(mixed older/0.4 folders are refused; rewrite the whole folder as '0.4')"
                )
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

    replaceable_junk_reasons: list[str] = []
    if cls.kind in ("new_with_data", "data_add", "data_edit"):
        if not isinstance(data_doc, dict):
            meta_problems.append("data.yaml must be a YAML mapping")
        else:
            meta_problems.extend(
                _cross_check_data_provenance(raw_blobs["data.yaml"], data_doc, label="data.yaml")
            )
            d_prov = data_doc.get("provenance") if isinstance(data_doc.get("provenance"), dict) else {}
            d_contrib = d_prov.get("contributor")
            d_uid = d_prov.get("contributor_id")
            if cls.kind in ("new_with_data", "data_add") or is_own_data_edit:
                meta_problems.extend(
                    _check_data_provenance_matches_author(
                        data_doc.get("paper_id"),
                        d_contrib,
                        d_uid,
                        label="data.yaml",
                        expected_pmcid=cls.pmcid,
                        author_login=author_login,
                        author_id=author_id,
                    )
                )
            else:
                meta_problems.extend(main_data_xcheck_errs)
                main_d_prov = (main_data_doc.get("provenance") or {}) if isinstance(main_data_doc, dict) else {}
                main_d_contrib = main_d_prov.get("contributor")
                main_d_uid = main_d_prov.get("contributor_id")
                if data_doc.get("paper_id") != cls.pmcid:
                    meta_problems.append(f"data.yaml paper_id {data_doc.get('paper_id')!r} must equal {cls.pmcid!r}")
                same_prov = (
                    not isinstance(d_uid, bool)
                    and d_uid == main_d_uid
                    and isinstance(d_contrib, str)
                    and isinstance(main_d_contrib, str)
                    and d_contrib.lower() == main_d_contrib.lower()
                )
                if same_prov:
                    is_suggestion = True
                else:
                    author_matches = not _check_data_provenance_matches_author(
                        data_doc.get("paper_id"),
                        d_contrib,
                        d_uid,
                        label="data.yaml",
                        expected_pmcid=cls.pmcid,
                        author_login=author_login,
                        author_id=author_id,
                    )
                    if author_matches and _main_data_is_replaceable_junk(repo_root, cls.folder):
                        replaceable_junk_reasons.append(
                            f"data.yaml replacement for replaceable_junk entry by {author_login} requires owner review"
                        )
                    else:
                        meta_problems.append(
                            "third-party data.yaml edit must keep original provenance (as a suggestion) "
                            "unless the main entry is flagged replaceable_junk"
                        )

    if cls.kind == "reproduction_add":
        import yaml
        from a4b.paper_check_v02 import _NoAliasLoader

        repro_rel = next(iter(cls.files_by_name))
        repro_doc = repro_docs.get(repro_rel)
        if not isinstance(repro_doc, dict):
            meta_problems.append(f"{repro_rel} must be a YAML mapping")
        else:
            meta_problems.extend(
                _cross_check_data_provenance(raw_blobs[repro_rel], repro_doc, label=repro_rel)
            )
            r_prov = repro_doc.get("provenance") if isinstance(repro_doc.get("provenance"), dict) else {}
            meta_problems.extend(
                _check_data_provenance_matches_author(
                    repro_doc.get("paper_id"),
                    r_prov.get("contributor"),
                    r_prov.get("contributor_id"),
                    label=repro_rel,
                    expected_pmcid=cls.pmcid,
                    author_login=author_login,
                    author_id=author_id,
                )
            )
        try:
            main_data_bytes = (repo_root / cls.folder / "data.yaml").read_bytes()
            main_data_doc = yaml.load(main_data_bytes.decode("utf-8"), Loader=_NoAliasLoader)
        except (UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
            raise GateError(f"main {cls.folder}/data.yaml is invalid YAML: {exc}") from exc
        meta_problems.extend(
            _cross_check_data_provenance(main_data_bytes, main_data_doc, label=f"{cls.folder}/data.yaml (main)")
        )
        main_d_prov = (main_data_doc.get("provenance") or {}) if isinstance(main_data_doc, dict) else {}
        main_d_uid = main_d_prov.get("contributor_id")
        data_owner_id = main_d_uid if (type(main_d_uid) is int and main_d_uid >= 1) else None
        self_reason = _self_reproduction_reason(
            author_login,
            author_id,
            data_owner_id,
            main_d_prov.get("contributor"),
            main_d_uid,
        )
        if self_reason:
            meta_problems.append(self_reason)
        for existing_rel, existing_doc in sorted(repro_docs.items()):
            if existing_rel == repro_rel or not isinstance(existing_doc, dict):
                continue
            meta_problems.extend(
                _cross_check_data_provenance(raw_blobs[existing_rel], existing_doc, label=existing_rel)
            )
            ex_uid = (existing_doc.get("provenance") or {}).get("contributor_id")
            if not isinstance(ex_uid, bool) and ex_uid == author_id:
                meta_problems.append(
                    f"duplicate reproduction by contributor_id {author_id} (already in {existing_rel})"
                )

    if cls.kind == "edit" and "paper.yaml" in cls.files_by_name and paper_doc.get("access_status") != "open_access_reuse":
        import yaml
        from a4b.paper_check_v02 import _NoAliasLoader

        main_folder = repo_root / cls.folder
        stored_reviews = (main_folder / "reviews").is_dir() and any((main_folder / "reviews").glob("*.yaml"))
        try:
            main_paper = yaml.load((main_folder / "paper.yaml").read_text(encoding="utf-8"), Loader=_NoAliasLoader)
        except Exception:
            was_open = True
        else:
            was_open = not isinstance(main_paper, dict) or main_paper.get("access_status") == "open_access_reuse"
        if stored_reviews and was_open:
            review_flag_reasons.append(
                f"access_status changes from open_access_reuse to {paper_doc.get('access_status')!r} on a paper whose reviews store quotes; owner review"
            )

    if cls.kind in ("review_add", "review_amend"):
        if paper_doc.get("access_status") != "open_access_reuse" and not any("access_status" in r for r in main_review_flags):
            review_flag_reasons.append(
                f"access_status is {paper_doc.get('access_status')!r}; only open_access_reuse papers take reviews"
            )

    if meta_problems:
        return result("fail", cls.pmcid, meta_problems, mode="suggestion" if is_suggestion else cls.kind)

    if cls.kind == "reproduction_add":
        cap_problem = _receipt_cap_problem(repo_root, author_id)
        if cap_problem:
            return result("fail", cls.pmcid, [cap_problem], mode=cls.kind)

    if cls.kind in ("new_with_data", "data_add", "data_edit"):
        orphaned = ((stage_out or {}).get("check_data") or {}).get("orphaned_claims") or []
        if orphaned:
            claim_ids = sorted({str(o.get("claim_id") or "") for o in orphaned if isinstance(o, dict)})
            return result(
                "fail", cls.pmcid, [f"claim_evidence names claim_id(s) not in claims.yaml: {', '.join(claim_ids)}"],
                mode="suggestion" if is_suggestion else cls.kind,
            )

    cp_out = (stage_out or {}).get("check_paper") or {}
    completeness = cp_out.get("completeness") if isinstance(cp_out, dict) else None
    completeness_summary: dict[str, Any] | None = None
    if isinstance(completeness, dict) and completeness.get("status") == "checked":
        completeness_summary = {
            "status": "checked",
            "n_claims": int(completeness.get("n_claims") or 0),
            "n_figures": int(completeness.get("n_figures") or 0),
            "n_tables": int(completeness.get("n_tables") or 0),
            "word_count": int(completeness.get("word_count") or 0),
            "result_stat_sentences": int(completeness.get("result_stat_sentences") or 0),
            "uncovered_figures": [int(x) for x in (completeness.get("uncovered_figures") or [])],
            "uncovered_tables": [int(x) for x in (completeness.get("uncovered_tables") or [])],
            "claims_per_figure": completeness.get("claims_per_figure"),
            "sparse_flag": bool(completeness.get("sparse_flag")),
            "severe_sparse_flag": bool(completeness.get("severe_sparse_flag")),
        }

    # Soft limits, orphaned claims, replaceable_junk replacement, & body rules -> flag
    flag_reasons = (
        check_soft_limits(raw_blobs, docs, classification=cls)
        + check_body_rules(pr.get("body"), cls.pmcid)
        + replaceable_junk_reasons
        + main_review_flags
        + review_flag_reasons
    )
    if cls.kind == "edit" and "claims.yaml" in cls.files_by_name and "data.yaml" in raw_blobs:
        cd_out = (stage_out or {}).get("check_data") or {}
        orphaned = cd_out.get("orphaned_claims") or []
        if orphaned:
            claim_ids = sorted({str(o.get("claim_id") or "") for o in orphaned if isinstance(o, dict) and o.get("claim_id")})
            flag_reasons.append(
                f"editing claims.yaml orphaned {len(orphaned)} claim_evidence row(s) in data.yaml: "
                f"{', '.join(claim_ids) or 'unknown'}"
            )

    extra_summary: dict[str, Any] = {}
    if completeness_summary is not None:
        extra_summary["completeness"] = completeness_summary

    mode = "suggestion" if is_suggestion else cls.kind
    if flag_reasons:
        return result("flag", cls.pmcid, flag_reasons, mode=mode, **extra_summary)
    if is_suggestion and not approved_by_comment:
        return result(
            "suggest", cls.pmcid, ["passed all checks; awaiting contributor or owner approval"],
            mode="suggestion", **extra_summary,
        )
    if (
        cls.kind in ("new", "new_with_data")
        and paper_doc.get("kind") == "research"
        and completeness_summary is not None
        and completeness_summary.get("severe_sparse_flag")
    ):
        n_claims = completeness_summary["n_claims"]
        n_figures = completeness_summary["n_figures"]
        n_tables = completeness_summary["n_tables"]
        word_count = completeness_summary["word_count"]
        cpf = completeness_summary.get("claims_per_figure")
        if isinstance(cpf, (int, float)) and not isinstance(cpf, bool) and math.isfinite(cpf):
            cpf_text = f"{cpf:.2f}"
        elif n_figures > 0:
            cpf_text = f"{n_claims / n_figures:.2f}"
        else:
            cpf_text = "n/a"
        uncovered_figs = completeness_summary["uncovered_figures"]
        uncovered_tabs = completeness_summary["uncovered_tables"]
        suggest_reasons = [
            f"entry reports {n_claims} claim(s) across {n_figures} main figure(s) "
            f"({cpf_text} claims/figure, below 1.00), {n_tables} main table(s), and ~{word_count} words",
        ]
        if uncovered_figs:
            suggest_reasons.append(f"uncovered main figure(s): {', '.join(str(x) for x in uncovered_figs)}")
        if uncovered_tabs:
            suggest_reasons.append(f"uncovered main table(s): {', '.join(str(x) for x in uncovered_tabs)}")
        suggest_reasons.append(
            "please ask your agent to read the remaining Results subsections and extract claims from the "
            "uncovered main figures and tables (or note why a figure/table has no extractable claims) "
            "before re-pushing"
        )
        return result("suggest", cls.pmcid, suggest_reasons, mode=mode, **extra_summary)
    return result("merge", cls.pmcid, [], mode=mode, **extra_summary)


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


def _verify_for_merge(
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
) -> tuple[FileClassification, str, str, str, dict[str, str | None]]:
    """Re-verify PR, main state, ownership and approval; return (classification, title, message, clone_url, head_ids)."""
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
    if not author_login or not isinstance(author_id, int) or isinstance(author_id, bool) or _is_ghost_user(user):
        raise GateError("PR author login or numeric id is invalid")

    commits_err = _validate_commits_count(pr)
    if commits_err:
        raise GateError(f"PR #{pr_number}: {commits_err}")

    changed_files_count = int(pr.get("changed_files") or 0)
    files = api.list_pr_files(pr_number)
    cls = classify_pr_files(files, changed_files_count, repo_root)
    if cls.kind not in ("new", "edit", "new_with_data", "data_add", "data_edit", "reproduction_add", "review_add", "review_amend"):
        raise GateError(f"merge refused: classification is {cls.kind!r} ({'; '.join(cls.reasons)})")
    if event == "issue_comment" and cls.kind in ("new_with_data", "data_add", "reproduction_add", "review_add", "review_amend"):
        raise GateError(f"merge refused: {cls.kind} is never merged from an issue_comment event")
    body_problems = check_body_rules(pr.get("body"), cls.pmcid)
    if body_problems:
        raise GateError(f"merge refused: body rules failed ({'; '.join(body_problems)})")

    raw_blobs, fetch_problems = fetch_and_verify_blobs(
        clone_url, pr_number, checked_sha, cls, repo_root, allow_local_remote=allow_local_remote,
    )
    if fetch_problems or raw_blobs is None:
        raise GateError(f"merge refused: blob verification failed ({'; '.join(fetch_problems)})")

    owner = owner_login or api.repo.split("/", 1)[0]
    paper_text = raw_blobs["paper.yaml"].decode("utf-8", errors="replace")
    if cls.kind in ("new", "new_with_data", "edit"):
        line_problems = check_paper_yaml_line_lengths(paper_text)
        if line_problems:
            raise GateError(f"merge refused: {'; '.join(line_problems)}")

    head_ids = extract_paper_ids_regex(paper_text)

    if cls.kind in ("new", "new_with_data"):
        dup_problems = find_duplicate_ids_on_main(repo_root, cls.pmcid, head_ids.get("pmid"), head_ids.get("doi"))
        if dup_problems:
            raise GateError(f"merge refused: duplicate on fresh main ({'; '.join(dup_problems)})")
        if head_ids.get("contributor") != author_login:
            raise GateError("merge refused: provenance.contributor does not match PR author")
        if cls.kind == "new_with_data":
            data_prov = extract_data_provenance_stdlib(raw_blobs["data.yaml"].decode("utf-8"))
            d_probs = _check_data_provenance_matches_author(
                data_prov["paper_id"],
                data_prov["contributor"],
                data_prov["contributor_id"],
                label="data.yaml",
                expected_pmcid=cls.pmcid,
                author_login=author_login,
                author_id=author_id,
            )
            if d_probs:
                raise GateError(f"merge refused: {'; '.join(d_probs)}")
            title = f"Add paper and data {cls.pmcid} (#{pr_number})"
            message = f"Automated trusted paper gate merge for {cls.pmcid} with data (PR #{pr_number})."
        else:
            title = f"Add paper {cls.pmcid} (#{pr_number})"
            message = f"Automated trusted paper gate merge for {cls.pmcid} (PR #{pr_number})."
    elif cls.kind == "edit":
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
            if not _is_approver(comment, owner, original_contributor_id):
                raise GateError("merge refused: approval commenter is neither original contributor nor owner")
            title = f"Update paper {cls.pmcid} (approved suggestion, #{pr_number})"
            message = f"Automated trusted paper gate merge of approved suggestion for {cls.pmcid} (PR #{pr_number})."
    elif cls.kind == "data_add":
        paper_owner_id = lookup_original_contributor_id(api, repo_root, cls.folder)
        if paper_owner_id is None or author_id != paper_owner_id:
            raise GateError("merge refused: data.yaml may be added automatically only by the paper's contributor")
        data_prov = extract_data_provenance_stdlib(raw_blobs["data.yaml"].decode("utf-8"))
        d_probs = _check_data_provenance_matches_author(
            data_prov["paper_id"],
            data_prov["contributor"],
            data_prov["contributor_id"],
            label="data.yaml",
            expected_pmcid=cls.pmcid,
            author_login=author_login,
            author_id=author_id,
        )
        if d_probs:
            raise GateError(f"merge refused: {'; '.join(d_probs)}")
        title = f"Add data for {cls.pmcid} (#{pr_number})"
        message = f"Automated trusted paper gate merge for {cls.pmcid} data.yaml (PR #{pr_number})."
    elif cls.kind == "data_edit":
        data_prov = extract_data_provenance_stdlib(raw_blobs["data.yaml"].decode("utf-8"))
        if data_prov["paper_id"] != cls.pmcid:
            raise GateError(f"merge refused: data.yaml paper_id {data_prov['paper_id']!r} != {cls.pmcid!r}")
        main_data_text = (repo_root / cls.folder / "data.yaml").read_text(encoding="utf-8")
        main_data_prov = extract_data_provenance_stdlib(main_data_text)
        main_d_uid = main_data_prov["contributor_id"]
        data_owner_id = main_d_uid if (type(main_d_uid) is int and main_d_uid >= 1) else None
        is_own_data_edit = data_owner_id is not None and author_id == data_owner_id
        if is_own_data_edit:
            if event == "issue_comment":
                raise GateError("merge refused: an own data_edit is never merged from an issue_comment event")
            d_probs = _check_data_provenance_matches_author(
                data_prov["paper_id"],
                data_prov["contributor"],
                data_prov["contributor_id"],
                label="data.yaml",
                expected_pmcid=cls.pmcid,
                author_login=author_login,
                author_id=author_id,
            )
            if d_probs:
                raise GateError(f"merge refused: {'; '.join(d_probs)}")
            title = f"Update data for {cls.pmcid} (#{pr_number})"
            message = f"Automated trusted paper gate update for {cls.pmcid} data.yaml (PR #{pr_number})."
        else:
            same_prov = (
                data_prov["contributor_id"] == main_data_prov["contributor_id"]
                and isinstance(data_prov["contributor"], str)
                and isinstance(main_data_prov["contributor"], str)
                and data_prov["contributor"].lower() == main_data_prov["contributor"].lower()
            )
            if not same_prov:
                raise GateError("merge refused: third-party data.yaml edit altered provenance")
            if event != "issue_comment" or comment_id is None:
                raise GateError("merge refused: data.yaml suggestion has no approval comment")
            comment = api.get_comment(comment_id)
            ok, why = parse_approval_comment(comment, checked_sha)
            if not ok:
                raise GateError(f"merge refused: approval comment invalid ({why})")
            if not _is_approver(comment, owner, data_owner_id):
                raise GateError("merge refused: approval commenter is neither data.yaml contributor nor owner")
            title = f"Update data for {cls.pmcid} (approved suggestion, #{pr_number})"
            message = f"Automated trusted paper gate merge of approved data.yaml suggestion for {cls.pmcid} (PR #{pr_number})."
    elif cls.kind == "reproduction_add":
        repro_rel = next(iter(cls.files_by_name))
        if Path(repro_rel).stem != author_login.lower():
            raise GateError(f"merge refused: reproduction filename {repro_rel!r} does not match {author_login.lower()!r}")
        repro_prov = extract_data_provenance_stdlib(raw_blobs[repro_rel].decode("utf-8"))
        r_probs = _check_data_provenance_matches_author(
            repro_prov["paper_id"],
            repro_prov["contributor"],
            repro_prov["contributor_id"],
            label=repro_rel,
            expected_pmcid=cls.pmcid,
            author_login=author_login,
            author_id=author_id,
        )
        if r_probs:
            raise GateError(f"merge refused: {'; '.join(r_probs)}")
        main_data_text = (repo_root / cls.folder / "data.yaml").read_text(encoding="utf-8")
        main_data_prov = extract_data_provenance_stdlib(main_data_text)
        main_d_uid = main_data_prov["contributor_id"]
        data_owner_id = main_d_uid if (type(main_d_uid) is int and main_d_uid >= 1) else None
        self_reason = _self_reproduction_reason(
            author_login,
            author_id,
            data_owner_id,
            main_data_prov["contributor"],
            main_d_uid,
        )
        if self_reason:
            raise GateError(f"merge refused: {self_reason}")
        cap_problem = _receipt_cap_problem(repo_root, author_id)
        if cap_problem:
            raise GateError(f"merge refused: {cap_problem}")
        for rel, blob in sorted(raw_blobs.items()):
            if rel == repro_rel or not rel.startswith("reproductions/"):
                continue
            ex_prov = extract_data_provenance_stdlib(blob.decode("utf-8"))
            if ex_prov["contributor_id"] == author_id:
                raise GateError(f"merge refused: duplicate contributor_id {author_id} across reproductions/")
        title = f"Add data reproduction for {cls.pmcid} by {author_login.lower()} (#{pr_number})"
        message = f"Automated trusted paper gate merge for {cls.pmcid} reproduction (PR #{pr_number})."
    elif cls.kind == "review_amend":
        review_rel = next(iter(cls.files_by_name))
        amend_verdict, amend_reasons = _amendment_main_side(repo_root, cls, author_id)
        if amend_verdict != "ok":
            raise GateError(f"merge refused: {'; '.join(amend_reasons)}")
        main_verdict, main_reasons, _ = _review_main_side(api, repo_root, cls, author_login, author_id, amend=True)
        if main_verdict != "ok":
            raise GateError(f"merge refused: {'; '.join(main_reasons)}")
        r_probs = _amendment_identity_problems(
            (repo_root / cls.folder / review_rel).read_text(encoding="utf-8"), raw_blobs[review_rel].decode("utf-8"),
            label=review_rel, pmcid=cls.pmcid, author_id=author_id,
        )
        if r_probs:
            raise GateError(f"merge refused: {'; '.join(r_probs)}")
        title = f"Amend claim review for {cls.pmcid} by {author_login.lower()} (#{pr_number})"
        message = f"Automated trusted paper gate merge for {cls.pmcid} claim review amendment (PR #{pr_number})."
    else:  # cls.kind == "review_add"
        review_rel = next(iter(cls.files_by_name))
        if Path(review_rel).stem != author_login.lower():
            raise GateError(f"merge refused: review filename {review_rel!r} does not match {author_login.lower()!r}")
        main_verdict, main_reasons, _ = _review_main_side(api, repo_root, cls, author_login, author_id)
        if main_verdict != "ok":
            raise GateError(f"merge refused: {'; '.join(main_reasons)}")
        r_probs = _review_identity_problems(
            raw_blobs[review_rel].decode("utf-8"), label=review_rel, pmcid=cls.pmcid,
            author_login=author_login, author_id=author_id, claims_raw=raw_blobs["claims.yaml"],
        )
        if r_probs:
            raise GateError(f"merge refused: {'; '.join(r_probs)}")
        title = f"Add claim review for {cls.pmcid} by {author_login.lower()} (#{pr_number})"
        message = f"Automated trusted paper gate merge for {cls.pmcid} claim review (PR #{pr_number})."

    return cls, title, message, clone_url, head_ids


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
    github_output: str | Path | None = None,
) -> dict[str, str]:
    """Stdlib + git only merge job: relies on a passing `run_check` on `checked_sha`; re-verifies on fresh main, merges, then rescans for cross-paper duplicates."""
    merge_started = time.monotonic()
    for merge_attempt in range(1, MERGE_BASE_MODIFIED_ATTEMPTS + 1):
        for _ in range(MERGE_VERIFY_ATTEMPTS):
            cls, title, message, clone_url, head_ids = _verify_for_merge(
                api, repo_root, pr_number, checked_sha, event,
                comment_id=comment_id, remote_url=remote_url, allow_local_remote=allow_local_remote,
                owner_login=owner_login, refresh_main=refresh_main,
            )
            verified_main = _git(repo_root, "rev-parse", "HEAD").stdout.decode("ascii").strip()
            if not refresh_main:
                break
            refresh_main_checkout(repo_root, clone_url, allow_local_remote=allow_local_remote)
            if _git(repo_root, "rev-parse", "HEAD").stdout.decode("ascii").strip() == verified_main:
                break
        else:
            raise GateError(f"merge refused: main kept moving during {MERGE_VERIFY_ATTEMPTS} verification attempts")

        pre_merge_main_sha = _git(repo_root, "rev-parse", "HEAD").stdout.decode("ascii").strip()
        try:
            merge_resp = api.merge_pr(pr_number, checked_sha, title, message)
            break
        except GitHubHTTPError as exc:
            if exc.status_code == 403 and not exc.rate_limited:
                print(
                    f"::warning::PR #{pr_number} merge returned HTTP 403 "
                    f"(commonly behind main across workflow changes; update branch and re-run): {exc}",
                    file=sys.stderr,
                )
                return {"merged": "false", "merge_status": MERGE_STATUS_403, "pages_dispatched": "false"}
            if (
                exc.status_code == 405
                and not exc.rate_limited
                and MERGE_BASE_MODIFIED_TEXT in str(exc)
                and refresh_main
                and merge_attempt < MERGE_BASE_MODIFIED_ATTEMPTS
                and time.monotonic() - merge_started < MERGE_RETRY_DEADLINE_S
            ):
                print(
                    f"::warning::PR #{pr_number} merge lost a race to another merge (attempt {merge_attempt}); "
                    "re-verifying on fresh main",
                    file=sys.stderr,
                )
                time.sleep(MERGE_BASE_MODIFIED_BACKOFF_S * merge_attempt + (pr_number % 5) * 0.5)
                continue
            raise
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
    allowed_folder_paths = {str(f.get("filename") or "") for f in cls.files_by_name.values()}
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

    if refresh_main and cls.kind in ("new", "new_with_data"):
        refresh_main_checkout(repo_root, clone_url, allow_local_remote=allow_local_remote)
        dup_problems = find_duplicate_ids_on_main(
            repo_root, cls.pmcid, head_ids.get("pmid"), head_ids.get("doi"), exclude_folder=cls.folder,
        )
        if dup_problems:
            if github_output:
                write_github_output(
                    github_output,
                    {
                        "merged": "false",
                        "merge_status": MERGE_STATUS_DUP,
                        "merge_detail": _sanitize_merge_detail("; ".join(dup_problems)),
                        "pages_dispatched": "false",
                    },
                )
            msg = (
                f"PR #{pr_number} WAS MERGED ({merge_sha}), but main now holds a duplicate id "
                f"({'; '.join(dup_problems)}); owner must resolve"
            )
            print(f"::error::{msg}", file=sys.stderr)
            raise GateError(msg)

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
    if cls.kind in ("new", "new_with_data", "edit"):
        try:
            api.dispatch_trusted_verifications("main", {"paper_ids": cls.pmcid, "reconcile": "true"})
        except GateError as exc:
            print(
                f"::warning::Trusted verifications workflow dispatch failed after merge (scheduled reconcile will recover): {exc}",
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
    merge_status: str = "",
    merge_detail: str = "",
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
    summary.setdefault("pr_number", pr_number)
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
                if merge_status == MERGE_STATUS_DUP:
                    safe_detail = _sanitize_merge_detail(merge_detail) if merge_detail else "see merge job log"
                    summary.setdefault("reasons", []).append(
                        f"pull request was merged, but main now holds a duplicate id ({safe_detail}); owner must resolve"
                    )
                else:
                    summary.setdefault("reasons", []).append(
                        f"pull request was merged, but the post-merge check failed (result={merge_result})"
                    )
            elif merge_status == MERGE_STATUS_403:
                effective_verdict = "fail"
                summary["merge_403"] = True
                summary.setdefault("reasons", []).append(
                    f"merge returned HTTP 403; sync with main (`gh pr update-branch {pr_number}` or press Update branch) "
                    "and note 403 can also have other causes"
                )
            else:
                effective_verdict = "fail"
                summary["retry_status"] = "merge_cancelled" if merge_result == "cancelled" else "merge_failed"
                summary.setdefault("reasons", []).append(f"merge job did not succeed (result={merge_result})")

    desired_label: str | None = {
        "merge": "checked",
        "suggest": "suggestion",
        "flag": "needs-owner",
        "fail": None,
    }[effective_verdict]
    if pr_is_merged and merge_status == MERGE_STATUS_DUP:
        desired_label = "needs-owner"

    existing_labels = set(api.list_issue_labels(pr_number))
    for lb in GATE_LABELS:
        if lb in existing_labels and lb != desired_label:
            api.remove_label(pr_number, lb)
    if desired_label and desired_label not in existing_labels:
        api.add_labels(pr_number, [desired_label])

    comment_body = render_sticky_comment(effective_verdict, pmcid, checked_sha, summary)
    total = pr.get("comments")
    if isinstance(total, int) and not isinstance(total, bool) and total > 100:
        existing_comments = api.list_issue_comments(pr_number, total)
    else:
        existing_comments = api.list_issue_comments(pr_number)
    sticky = _find_sticky_comment(existing_comments)
    if sticky and isinstance(sticky.get("id"), int):
        api.update_comment(sticky["id"], comment_body)
    else:
        api.create_comment(pr_number, comment_body)
    queued = _find_queued_comment([c for c in existing_comments if c is not sticky])
    if queued is not None and queued["body"] != QUEUED_DONE_BODY:
        api.update_comment(queued["id"], QUEUED_DONE_BODY)
    if QUEUED_LABEL in existing_labels:
        api.remove_label(pr_number, QUEUED_LABEL)


# ---------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ci_paper_gate.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pre = sub.add_parser("preflight")
    p_pre.add_argument("--repo", required=True)
    p_pre.add_argument("--pr", required=True)
    p_pre.add_argument("--comment-id", required=True)
    p_pre.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))

    p_pb = sub.add_parser("pushbound")
    p_pb.add_argument("--repo", required=True)
    p_pb.add_argument("--actor", required=True)
    p_pb.add_argument("--author-id", required=True)
    p_pb.add_argument("--queued", required=True, choices=("true", "false"))
    p_pb.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))

    p_q = sub.add_parser("queue")
    p_q.add_argument("--repo", required=True)
    p_q.add_argument("--pr", required=True)
    p_q.add_argument("--refused", required=True, choices=("true", "false"))
    p_q.add_argument("--comments", required=True)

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
    p_mrg.add_argument("--checked-claims", default="")
    p_mrg.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))

    p_rep = sub.add_parser("report")
    p_rep.add_argument("--repo", required=True)
    p_rep.add_argument("--pr", required=True)
    p_rep.add_argument("--verdict", required=True)
    p_rep.add_argument("--checked-sha", required=True)
    p_rep.add_argument("--pmcid", default="")
    p_rep.add_argument("--summary-b64", required=True)
    p_rep.add_argument("--merge-result", default="")
    p_rep.add_argument("--merge-status", default="")
    p_rep.add_argument("--merge-detail", default="")
    p_rep.add_argument("--pages-dispatched", default="")

    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN")
    api = GitHubAPI(args.repo, token=token)

    if args.cmd == "pushbound":
        author_id = validate_positive_int(args.author_id, "author_id")
        ok = run_pushbound(api, args.actor, author_id=author_id)
        write_github_output(
            args.github_output,
            {"proceed": "true" if ok else "false", "skip_queue": "true" if not ok and args.queued == "true" else "false"},
        )
        return 0

    pr_num = validate_positive_int(args.pr, "pr")

    if args.cmd == "queue":
        run_queue_job(api, pr_num, args.refused == "true", validate_nonneg_int(args.comments, "comments"))
        return 0

    if args.cmd == "preflight":
        cid = validate_positive_int(args.comment_id, "comment_id")
        event_payload: dict[str, Any] | None = None
        event_path = os.environ.get("GITHUB_EVENT_PATH")
        if event_path and Path(event_path).is_file():
            try:
                loaded = json.loads(Path(event_path).read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    event_payload = loaded
            except (OSError, ValueError):
                event_payload = None
        ok = run_preflight(api, pr_num, cid, event_payload=event_payload)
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
        set_checked_claims(args.checked_claims)
        out = run_merge(
            api, args.repo_root.resolve(), pr_num, args.checked_sha, args.event,
            comment_id=cid, refresh_main=args.refresh_main,
            github_output=args.github_output,
        )
        write_github_output(args.github_output, out)
        return 0 if out.get("merged") == "true" else 1

    if args.cmd == "report":
        run_report(
            api,
            pr_num,
            args.verdict,
            args.checked_sha,
            args.pmcid,
            args.summary_b64,
            merge_result=args.merge_result,
            merge_status=args.merge_status,
            merge_detail=args.merge_detail,
            pages_dispatched=args.pages_dispatched,
        )
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
