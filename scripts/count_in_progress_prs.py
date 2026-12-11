"""Count open non-stale draft pull requests via the GitHub REST API.

Writes a compact JSON summary used by ``web/build.py --in-progress-json`` to
show live in-progress paper count on the homepage without a backend server.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable
import urllib.error
import urllib.request

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.append(_SCRIPTS_DIR)

from _paper_gate.telemetry import RateLimitTracker, flush_tracker_outputs  # noqa: E402

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
API_BASE = "https://api.github.com"
MAX_PAGES = 50


class GitHubApiError(RuntimeError):
    """Raised when the GitHub API request fails or returns unexpected data."""


def _parse_iso_utc(raw: Any, field: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise GitHubApiError(f"PR entry missing ISO-8601 timestamp in {field!r}")
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise GitHubApiError(f"invalid ISO-8601 timestamp {raw!r} in {field!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_next_url(link_header: str | None) -> str | None:
    if not link_header:
        return None
    match = NEXT_LINK_RE.search(link_header)
    if not match:
        return None
    next_url = match.group(1).strip()
    if not next_url.startswith(f"{API_BASE}/"):
        raise GitHubApiError(f"refusing non-GitHub-API pagination URL: {next_url!r}")
    return next_url


def _default_get_json(
    url: str,
    headers: dict[str, str],
    timeout: float,
    *,
    tracker: RateLimitTracker | None = None,
) -> tuple[Any, str | None]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if tracker is not None:
                tracker.record_http_call("GET", getattr(resp, "headers", None), status_code=status)
            if status != 200:
                raise GitHubApiError(f"GitHub API returned HTTP {status} for {url}")
            link_header = resp.headers.get("Link") if resp.headers else None
            raw_bytes = resp.read()
    except urllib.error.HTTPError as exc:
        if tracker is not None:
            tracker.record_http_call("GET", getattr(exc, "headers", None), status_code=exc.code)
        raise GitHubApiError(f"GitHub API HTTP {exc.code} for {url}: {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise GitHubApiError(f"GitHub API request failed for {url}: {exc}") from exc

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GitHubApiError(f"GitHub API returned invalid JSON for {url}: {exc}") from exc
    return payload, link_header


def fetch_open_pulls(
    repo: str,
    *,
    token: str | None = None,
    per_page: int = 100,
    timeout: float = 15.0,
    fetcher: Callable[[str, dict[str, str], float], tuple[Any, str | None]] | None = None,
    tracker: RateLimitTracker | None = None,
) -> list[dict[str, Any]]:
    if not REPO_RE.fullmatch(repo):
        raise ValueError(f"invalid --repo {repo!r}; expected OWNER/REPO")
    if not (1 <= per_page <= 100):
        raise ValueError(f"--per-page must be in 1..100, got {per_page}")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError(f"--timeout must be finite and > 0, got {timeout}")

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "Python-urllib/3",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    pulls: list[dict[str, Any]] = []
    next_url: str | None = f"{API_BASE}/repos/{repo}/pulls?state=open&per_page={per_page}&page=1"
    page = 1

    while next_url is not None:
        if page > MAX_PAGES:
            raise GitHubApiError(f"exceeded {MAX_PAGES} pages fetching open PRs for {repo}")
        if fetcher is None:
            data, link_header = _default_get_json(next_url, headers, timeout, tracker=tracker)
        else:
            data, link_header = fetcher(next_url, headers, timeout)
            if tracker is not None:
                tracker.record_http_call("GET", None, status_code=200)
        if not isinstance(data, list):
            raise GitHubApiError(f"expected JSON array from {next_url}, got {type(data).__name__}")
        for idx, item in enumerate(data):
            if not isinstance(item, dict):
                raise GitHubApiError(f"expected PR object at index {idx}, got {type(item).__name__}")
            pulls.append(item)

        if link_header is not None:
            next_url = _extract_next_url(link_header)
        elif len(data) == per_page:
            next_url = f"{API_BASE}/repos/{repo}/pulls?state=open&per_page={per_page}&page={page + 1}"
        else:
            next_url = None
        page += 1

    return pulls


def count_in_progress_pulls(
    pulls: list[dict[str, Any]],
    *,
    stale_draft_hours: float = 6.0,
    now: datetime | None = None,
) -> tuple[int, int]:
    """Return ``(in_progress_drafts, open_prs)`` from open PR dicts."""
    if not math.isfinite(stale_draft_hours) or stale_draft_hours <= 0:
        raise ValueError(f"--stale-draft-hours must be finite and > 0, got {stale_draft_hours}")

    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = ref_now - timedelta(hours=stale_draft_hours)

    open_prs = 0
    in_progress_drafts = 0
    for pr in pulls:
        if pr.get("state") != "open":
            continue
        open_prs += 1
        if pr.get("draft") is True:
            updated_at = _parse_iso_utc(pr.get("updated_at"), "updated_at")
            if updated_at >= cutoff:
                in_progress_drafts += 1
    return in_progress_drafts, open_prs


def build_in_progress_summary(
    repo: str,
    *,
    stale_draft_hours: float = 6.0,
    token: str | None = None,
    per_page: int = 100,
    timeout: float = 15.0,
    now: datetime | None = None,
    allow_api_error: bool = False,
    fetcher: Callable[[str, dict[str, str], float], tuple[Any, str | None]] | None = None,
    tracker: RateLimitTracker | None = None,
) -> dict[str, Any]:
    if not REPO_RE.fullmatch(repo):
        raise ValueError(f"invalid --repo {repo!r}; expected OWNER/REPO")
    if not math.isfinite(stale_draft_hours) or stale_draft_hours <= 0:
        raise ValueError(f"--stale-draft-hours must be finite and > 0, got {stale_draft_hours}")

    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    checked_at = ref_now.strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        pulls = fetch_open_pulls(
            repo,
            token=token,
            per_page=per_page,
            timeout=timeout,
            fetcher=fetcher,
            tracker=tracker,
        )
        in_progress_drafts, open_prs = count_in_progress_pulls(
            pulls,
            stale_draft_hours=stale_draft_hours,
            now=ref_now,
        )
        return {
            "status": "ok",
            "repo": repo,
            "in_progress_drafts": in_progress_drafts,
            "open_prs": open_prs,
            "stale_draft_hours": float(stale_draft_hours),
            "checked_at": checked_at,
        }
    except GitHubApiError as exc:
        if not allow_api_error:
            raise
        print(f"warning: {exc}; recording status=unavailable", file=sys.stderr)
        return {
            "status": "unavailable",
            "repo": repo,
            "in_progress_drafts": None,
            "open_prs": None,
            "stale_draft_hours": float(stale_draft_hours),
            "checked_at": checked_at,
            "error": str(exc),
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Count open non-stale draft PRs via GitHub REST API and write JSON."
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="GitHub OWNER/REPO (defaults to GITHUB_REPOSITORY).",
    )
    parser.add_argument(
        "--out",
        required=True,
        help="Output JSON file path.",
    )
    parser.add_argument(
        "--stale-draft-hours",
        type=float,
        default=6.0,
        help="Maximum age in hours since updated_at for a draft PR to count as in progress (default: 6.0).",
    )
    parser.add_argument(
        "--per-page",
        type=int,
        default=100,
        help="GitHub API per_page size (1..100, default: 100).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="HTTP request timeout in seconds (default: 15.0).",
    )
    parser.add_argument(
        "--allow-api-error",
        action="store_true",
        help="On GitHub API/network errors, write status=unavailable JSON and exit 0.",
    )
    parser.add_argument(
        "--metrics-out",
        default=os.environ.get("A4B_METRICS_OUT"),
        help="Optional output path for rate-limit telemetry JSON.",
    )
    args = parser.parse_args(argv)

    if not args.repo:
        raise SystemExit("error: pass --repo OWNER/REPO or set GITHUB_REPOSITORY")

    token = os.environ.get("GITHUB_TOKEN") or None
    tracker = RateLimitTracker(job_name="build")
    try:
        summary = build_in_progress_summary(
            args.repo,
            stale_draft_hours=args.stale_draft_hours,
            token=token,
            per_page=args.per_page,
            timeout=args.timeout,
            allow_api_error=bool(args.allow_api_error),
            tracker=tracker,
        )
    finally:
        if args.metrics_out or os.environ.get("GITHUB_STEP_SUMMARY"):
            flush_tracker_outputs(tracker, metrics_out=args.metrics_out)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
