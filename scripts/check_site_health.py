"""Daily health check for the live Agents for Biology website and main build.

Stdlib-only script intended to run with ``python -I`` in GitHub Actions or locally.
Checks live endpoints, verifies the ``a4b-built-at`` meta timestamp freshness, optionally
compares against a locally built ``_site_dist/index.html``, writes a JSON report,
opens or updates a single ``site-health`` GitHub issue on failure, and closes open
workflow-managed ``site-health`` issues when a later check passes.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Iterator
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_SITE_URL = "https://agents4bio.com"
DEFAULT_MAX_AGE_HOURS = 36.0
DEFAULT_TIMEOUT = 15.0

API_BASE = "https://api.github.com"
HEALTH_ISSUE_LABEL = "site-health"
HEALTH_ISSUE_TITLE = "[site-health] agents4bio.com daily check failed"
HEALTH_ISSUE_MARKER = "<!-- a4b-site-health -->"
GITHUB_ACTIONS_BOT_ID = 41898282
GITHUB_ACTIONS_BOT_LOGIN = "github-actions[bot]"
MAX_ISSUE_PAGES = 20

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
BUILT_AT_META_NAME = "a4b-built-at"
BUILT_AT_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
TITLE_RE = re.compile(r"<title>(.*?)</title>", re.IGNORECASE | re.DOTALL)
HREF_PAGE_RE = re.compile(r'href="((?:[A-Za-z0-9_-]+/)*(?:index\.html|join\.txt))"')

UrlFetcher = Callable[[str, float], tuple[int, str]]
GitHubRequester = Callable[
    [str, str, dict[str, str], dict[str, Any] | None, float],
    tuple[int, Any, str | None],
]


class SiteFetchError(RuntimeError):
    """Raised when fetching a live site endpoint fails at the transport or decoding layer."""


class GitHubApiError(RuntimeError):
    """Raised when a GitHub REST API call fails or returns unexpected data."""


def _validate_site_url(site_url: str) -> str:
    cleaned = site_url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"invalid --site-url {site_url!r}; expected http(s)://host")
    return cleaned


def _default_fetch_url(url: str, timeout: float) -> tuple[int, str]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"refusing non-HTTP(S) URL: {url!r}")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Python-urllib/3"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read()
            text = raw.decode("utf-8", errors="replace")
        finally:
            exc.close()
        return int(exc.code), text
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SiteFetchError(f"request failed for {url}: {exc}") from exc

    try:
        return status, raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SiteFetchError(f"response from {url} is not valid UTF-8: {exc}") from exc


class _BuiltAtMetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.contents: list[str | None] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "meta":
            return
        attr_map = {k.lower(): v for k, v in attrs}
        if (attr_map.get("name") or "").strip().lower() == BUILT_AT_META_NAME:
            self.contents.append(attr_map.get("content"))


def extract_last_built(html_text: str) -> tuple[str, datetime]:
    """Extract and parse ``<meta name="a4b-built-at" content="YYYY-MM-DDTHH:MM:SSZ">`` from HTML."""
    parser = _BuiltAtMetaParser()
    parser.feed(html_text)
    parser.close()
    if not parser.contents:
        raise ValueError(
            'missing \'<meta name="a4b-built-at" content="YYYY-MM-DDTHH:MM:SSZ">\' tag in homepage HTML'
        )
    if len(parser.contents) > 1:
        raise ValueError(
            f'multiple \'<meta name="a4b-built-at">\' tags ({len(parser.contents)}) found in homepage HTML'
        )
    raw = parser.contents[0]
    stamp = raw.strip() if isinstance(raw, str) else ""
    if not BUILT_AT_ISO_RE.fullmatch(stamp):
        raise ValueError(
            f'malformed \'<meta name="a4b-built-at">\' content {raw!r}; expected YYYY-MM-DDTHH:MM:SSZ'
        )
    built_dt = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return stamp, built_dt


def extract_key_page_links(html_text: str) -> list[str]:
    """Return unique relative page links (``index.html``, ``.../index.html``, ``join.txt``) in order."""
    seen: set[str] = set()
    links: list[str] = []
    for match in HREF_PAGE_RE.finditer(html_text):
        href = match.group(1)
        if href not in seen:
            seen.add(href)
            links.append(href)
    return links


def _extract_title(html_text: str) -> str | None:
    match = TITLE_RE.search(html_text)
    if not match:
        return None
    return " ".join(match.group(1).split())


def check_site_health(
    *,
    site_url: str = DEFAULT_SITE_URL,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    timeout: float = DEFAULT_TIMEOUT,
    built_index: Path | None = None,
    now: datetime | None = None,
    fetcher: UrlFetcher | None = None,
) -> dict[str, Any]:
    """Check live site endpoints, build stamp freshness, and optional comparison with ``_site_dist/index.html``."""
    base_url = _validate_site_url(site_url)
    if not math.isfinite(max_age_hours) or max_age_hours <= 0:
        raise ValueError(f"--max-age-hours must be finite and > 0, got {max_age_hours}")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError(f"--timeout must be finite and > 0, got {timeout}")

    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    get_url = fetcher or _default_fetch_url

    errors: list[str] = []
    endpoints_report: dict[str, dict[str, Any]] = {}
    bodies: dict[str, str] = {}

    endpoint_specs = [
        (f"{base_url}/", "home"),
        (f"{base_url}/join.txt", "join_txt"),
        (f"{base_url}/robots.txt", "robots_txt"),
    ]

    for url, kind in endpoint_specs:
        entry: dict[str, Any] = {"status": None, "bytes": 0, "ok": False}
        try:
            status, body = get_url(url, timeout)
        except SiteFetchError as exc:
            entry["error"] = str(exc)
            errors.append(str(exc))
            endpoints_report[url] = entry
            continue

        entry["status"] = status
        entry["bytes"] = len(body.encode("utf-8"))
        if status != 200:
            msg = f"{url} returned HTTP {status} (expected 200)"
            entry["error"] = msg
            errors.append(msg)
        elif not body.strip():
            msg = f"{url} returned an empty response body"
            entry["error"] = msg
            errors.append(msg)
        elif kind == "home" and "Agents for Biology" not in body:
            msg = f"{url} missing expected 'Agents for Biology' content"
            entry["error"] = msg
            errors.append(msg)
        elif kind == "join_txt":
            head = body.lstrip()[:200].lower()
            if head.startswith("<!doctype html") or head.startswith("<html"):
                msg = f"{url} returned HTML instead of plain-text join instructions"
                entry["error"] = msg
                errors.append(msg)
            elif "Agents for Biology" not in body:
                msg = f"{url} missing expected 'Agents for Biology' content"
                entry["error"] = msg
                errors.append(msg)
            else:
                entry["ok"] = True
                bodies[kind] = body
        elif kind == "robots_txt":
            if "User-agent:" not in body or "Allow: /" not in body or "Disallow: /" in body:
                msg = f"{url} missing expected User-agent/Allow directives or unexpectedly disallows indexing"
                entry["error"] = msg
                errors.append(msg)
            else:
                entry["ok"] = True
                bodies[kind] = body
        else:
            entry["ok"] = True
            bodies[kind] = body

        endpoints_report[url] = entry

    live_built_at: str | None = None
    live_built_at_iso: str | None = None
    age_hours: float | None = None

    home_html = bodies.get("home")
    if home_html is not None:
        try:
            live_built_at, built_dt = extract_last_built(home_html)
        except ValueError as exc:
            errors.append(str(exc))
            endpoints_report[f"{base_url}/"]["ok"] = False
            endpoints_report[f"{base_url}/"]["error"] = str(exc)
        else:
            live_built_at_iso = built_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            age_hours = round((ref_now - built_dt).total_seconds() / 3600.0, 3)
            if age_hours > max_age_hours:
                msg = (
                    f"live build stamp {live_built_at!r} is stale "
                    f"(age {age_hours:.2f}h exceeds max {max_age_hours:.2f}h)"
                )
                errors.append(msg)

    built_report: dict[str, Any] | None = None
    if built_index is not None:
        built_report = {
            "path": str(built_index),
            "built_at": None,
            "expected_links": [],
            "missing_links": [],
            "ok": False,
        }
        if not built_index.is_file():
            errors.append(f"built index file not found: {built_index}")
        else:
            built_html = built_index.read_text(encoding="utf-8")
            if not built_html.strip():
                errors.append(f"built index file is empty: {built_index}")
            else:
                try:
                    local_stamp, _ = extract_last_built(built_html)
                    built_report["built_at"] = local_stamp
                except ValueError as exc:
                    errors.append(f"built index {built_index}: {exc}")

                expected_links = extract_key_page_links(built_html)
                built_report["expected_links"] = expected_links
                if not expected_links:
                    errors.append(f"built index {built_index} contains no expected page links")
                elif home_html is not None:
                    live_links = set(extract_key_page_links(home_html))
                    missing = [link for link in expected_links if link not in live_links]
                    built_report["missing_links"] = missing
                    if missing:
                        errors.append(
                            "live homepage is missing key page links from built index: "
                            + ", ".join(missing)
                        )
                    built_title = _extract_title(built_html)
                    live_title = _extract_title(home_html)
                    if built_title and live_title != built_title:
                        errors.append(
                            f"live homepage title {live_title!r} does not match built index title {built_title!r}"
                        )
                    if built_report["built_at"] is not None and not missing and (not built_title or live_title == built_title):
                        built_report["ok"] = True

    return {
        "status": "ok" if not errors else "unhealthy",
        "site_url": base_url,
        "checked_at": ref_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "live_built_at": live_built_at,
        "live_built_at_iso": live_built_at_iso,
        "age_hours": age_hours,
        "max_age_hours": float(max_age_hours),
        "endpoints": endpoints_report,
        "built_index": built_report,
        "errors": errors,
    }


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


def _default_github_request(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None,
    timeout: float,
) -> tuple[int, Any, str | None]:
    if not url.startswith(f"{API_BASE}/"):
        raise GitHubApiError(f"refusing non-GitHub-API URL: {url!r}")
    body_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            link_header = resp.headers.get("Link") if resp.headers else None
            raw_bytes = resp.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
        finally:
            exc.close()
        raise GitHubApiError(f"GitHub API HTTP {exc.code} for {method} {url}: {exc.reason} {detail}".strip()) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise GitHubApiError(f"GitHub API request failed for {method} {url}: {exc}") from exc

    if not raw_bytes:
        return status, None, link_header
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GitHubApiError(f"GitHub API returned invalid JSON for {method} {url}: {exc}") from exc
    return status, data, link_header


def _github_headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "User-Agent": "Python-urllib/3",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _github_call(
    requester: GitHubRequester,
    method: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None,
    timeout: float,
) -> tuple[int, Any, str | None]:
    status, data, link_header = requester(method, url, headers, payload, timeout)
    if not (200 <= status < 300):
        raise GitHubApiError(f"GitHub API HTTP {status} for {method} {url}: {data!r}")
    return status, data, link_header


def _iter_open_labeled_issues(
    repo: str,
    *,
    token: str,
    label: str = HEALTH_ISSUE_LABEL,
    timeout: float = DEFAULT_TIMEOUT,
    request_fn: GitHubRequester | None = None,
) -> Iterator[dict[str, Any]]:
    if not REPO_RE.fullmatch(repo):
        raise ValueError(f"invalid --repo {repo!r}; expected OWNER/REPO")
    if not token.strip():
        raise ValueError("GITHUB_TOKEN must be non-empty")

    requester = request_fn or _default_github_request
    headers = _github_headers(token)
    encoded_label = urllib.parse.quote(label, safe="")
    next_url: str | None = (
        f"{API_BASE}/repos/{repo}/issues?state=open&labels={encoded_label}&per_page=100&page=1"
    )
    page = 1

    while next_url is not None:
        if page > MAX_ISSUE_PAGES:
            raise GitHubApiError(f"exceeded {MAX_ISSUE_PAGES} pages listing open issues for {repo}")
        _, data, link_header = _github_call(requester, "GET", next_url, headers, None, timeout)
        if not isinstance(data, list):
            raise GitHubApiError(f"expected JSON list from {next_url}, got {type(data).__name__}")
        for item in data:
            if not isinstance(item, dict):
                continue
            if "pull_request" in item:
                continue
            if item.get("state") == "open":
                yield item

        if link_header is not None:
            next_url = _extract_next_url(link_header)
        elif len(data) == 100:
            next_url = (
                f"{API_BASE}/repos/{repo}/issues?state=open&labels={encoded_label}&per_page=100&page={page + 1}"
            )
        else:
            next_url = None
        page += 1


def find_open_health_issue(
    repo: str,
    *,
    token: str,
    label: str = HEALTH_ISSUE_LABEL,
    timeout: float = DEFAULT_TIMEOUT,
    request_fn: GitHubRequester | None = None,
) -> dict[str, Any] | None:
    """Return the existing open issue with ``label`` (ignoring pull requests), or ``None``."""
    return next(
        _iter_open_labeled_issues(
            repo,
            token=token,
            label=label,
            timeout=timeout,
            request_fn=request_fn,
        ),
        None,
    )


def _is_workflow_bot_user(user: Any) -> bool:
    if not isinstance(user, dict):
        return False
    if user.get("login") != GITHUB_ACTIONS_BOT_LOGIN:
        return False
    uid = user.get("id")
    if uid is not None and (isinstance(uid, bool) or uid != GITHUB_ACTIONS_BOT_ID):
        return False
    utype = user.get("type")
    if utype is not None and utype != "Bot":
        return False
    return True


def _is_managed_health_issue(
    item: dict[str, Any],
    *,
    repo: str,
    label: str = HEALTH_ISSUE_LABEL,
    title: str = HEALTH_ISSUE_TITLE,
) -> bool:
    if not isinstance(item, dict) or "pull_request" in item or item.get("state") != "open":
        return False
    number = item.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        return False

    raw_labels = item.get("labels")
    if not isinstance(raw_labels, list):
        return False
    label_names = {
        lbl.get("name") if isinstance(lbl, dict) else lbl
        for lbl in raw_labels
    }
    if label not in label_names:
        return False

    if item.get("title") != title:
        return False
    if not _is_workflow_bot_user(item.get("user")):
        return False

    body = item.get("body")
    if not isinstance(body, str):
        return False
    owner = repo.split("/", 1)[0]
    legacy_prefix = f"@{owner} Daily site health check failed for `{repo}`."
    return HEALTH_ISSUE_MARKER in body or body.startswith(legacy_prefix)


def format_health_issue_body(
    report: dict[str, Any] | None,
    *,
    repo: str,
    sha: str | None = None,
    run_url: str | None = None,
) -> str:
    """Format a clear markdown report pinging the repository owner."""
    owner = repo.split("/", 1)[0]
    lines = [f"@{owner} Daily site health check failed for `{repo}`.", ""]
    if sha:
        lines.append(f"- **Main commit:** `{sha}`")
    if run_url:
        lines.append(f"- **Workflow run:** {run_url}")

    if report is None:
        lines.append("- **Failure:** Site build or health check step failed before producing a health JSON report.")
        lines.append("")
        lines.append(HEALTH_ISSUE_MARKER)
        return "\n".join(lines) + "\n"

    lines.append(f"- **Site URL:** {report.get('site_url', DEFAULT_SITE_URL)}")
    lines.append(f"- **Checked at:** `{report.get('checked_at', 'unknown')}`")
    if report.get("live_built_at"):
        lines.append(
            f"- **Live build timestamp (`a4b-built-at`):** `{report['live_built_at']}` "
            f"(age: `{report.get('age_hours')}h`, max: `{report.get('max_age_hours')}h`)"
        )

    errors = report.get("errors") or []
    lines.append("")
    lines.append("### Errors")
    if errors:
        for err in errors:
            lines.append(f"- {err}")
    else:
        lines.append("- Health check exited non-zero with no error details recorded.")

    endpoints = report.get("endpoints") or {}
    if endpoints:
        lines.append("")
        lines.append("### Endpoints")
        for url, info in endpoints.items():
            status = info.get("status")
            ok = info.get("ok")
            extra = f" — {info['error']}" if info.get("error") else ""
            lines.append(f"- `{url}`: status=`{status}` ok=`{ok}`{extra}")

    lines.append("")
    lines.append(HEALTH_ISSUE_MARKER)
    return "\n".join(lines) + "\n"


def format_health_recovery_comment(
    report: dict[str, Any] | None,
    *,
    repo: str,
    sha: str | None = None,
    run_url: str | None = None,
    checked_at: str | None = None,
) -> str:
    """Format a brief recovery comment when the daily site health check passes."""
    resolved_at = (
        checked_at
        or (report.get("checked_at") if isinstance(report, dict) else None)
        or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    lines = [f"Daily site health check passed for `{repo}`; closing this issue.", ""]
    lines.append(f"- **Checked at:** `{resolved_at}`")
    if sha:
        lines.append(f"- **Main commit:** `{sha}`")
    if run_url:
        lines.append(f"- **Workflow run:** {run_url}")
    if isinstance(report, dict):
        if report.get("site_url"):
            lines.append(f"- **Site URL:** {report['site_url']}")
        if report.get("live_built_at"):
            lines.append(
                f"- **Live build timestamp (`a4b-built-at`):** `{report['live_built_at']}` "
                f"(age: `{report.get('age_hours')}h`, max: `{report.get('max_age_hours')}h`)"
            )
    return "\n".join(lines) + "\n"


def open_or_update_health_issue(
    repo: str,
    *,
    token: str,
    report: dict[str, Any] | None,
    sha: str | None = None,
    run_url: str | None = None,
    label: str = HEALTH_ISSUE_LABEL,
    title: str = HEALTH_ISSUE_TITLE,
    timeout: float = DEFAULT_TIMEOUT,
    request_fn: GitHubRequester | None = None,
) -> dict[str, Any]:
    """Open a ``site-health`` issue or comment on the existing open one to avoid duplicates."""
    if not REPO_RE.fullmatch(repo):
        raise ValueError(f"invalid --repo {repo!r}; expected OWNER/REPO")
    if not token.strip():
        raise ValueError("GITHUB_TOKEN must be non-empty")

    requester = request_fn or _default_github_request
    headers = _github_headers(token)
    body = format_health_issue_body(report, repo=repo, sha=sha, run_url=run_url)

    existing = find_open_health_issue(
        repo,
        token=token,
        label=label,
        timeout=timeout,
        request_fn=requester,
    )
    if existing is not None:
        issue_number = int(existing["number"])
        url = f"{API_BASE}/repos/{repo}/issues/{issue_number}/comments"
        _, comment, _ = _github_call(requester, "POST", url, headers, {"body": body}, timeout)
        html_url = (
            comment.get("html_url") if isinstance(comment, dict) else None
        ) or existing.get("html_url")
        return {
            "action": "commented",
            "issue_number": issue_number,
            "html_url": html_url,
        }

    url = f"{API_BASE}/repos/{repo}/issues"
    _, created, _ = _github_call(
        requester,
        "POST",
        url,
        headers,
        {"title": title, "body": body, "labels": [label]},
        timeout,
    )
    if not isinstance(created, dict) or "number" not in created:
        raise GitHubApiError(f"unexpected issue creation response from {url}: {created!r}")
    return {
        "action": "created",
        "issue_number": int(created["number"]),
        "html_url": created.get("html_url"),
    }


def close_open_health_issues(
    repo: str,
    *,
    token: str,
    report: dict[str, Any] | None = None,
    sha: str | None = None,
    run_url: str | None = None,
    checked_at: str | None = None,
    label: str = HEALTH_ISSUE_LABEL,
    title: str = HEALTH_ISSUE_TITLE,
    timeout: float = DEFAULT_TIMEOUT,
    request_fn: GitHubRequester | None = None,
) -> dict[str, Any]:
    """Comment on and close all open workflow-managed ``site-health`` issues."""
    if not REPO_RE.fullmatch(repo):
        raise ValueError(f"invalid --repo {repo!r}; expected OWNER/REPO")
    if not token.strip():
        raise ValueError("GITHUB_TOKEN must be non-empty")

    requester = request_fn or _default_github_request
    headers = _github_headers(token)
    matching = [
        item
        for item in _iter_open_labeled_issues(
            repo,
            token=token,
            label=label,
            timeout=timeout,
            request_fn=requester,
        )
        if _is_managed_health_issue(item, repo=repo, label=label, title=title)
    ]
    if not matching:
        return {"action": "noop", "closed_issues": []}

    comment_body = format_health_recovery_comment(
        report,
        repo=repo,
        sha=sha,
        run_url=run_url,
        checked_at=checked_at,
    )
    closed_issues: list[dict[str, Any]] = []
    for issue in matching:
        issue_number = int(issue["number"])
        comment_ep = f"{API_BASE}/repos/{repo}/issues/{issue_number}/comments"
        _, comment, _ = _github_call(
            requester,
            "POST",
            comment_ep,
            headers,
            {"body": comment_body},
            timeout,
        )
        issue_ep = f"{API_BASE}/repos/{repo}/issues/{issue_number}"
        _, closed, _ = _github_call(
            requester,
            "PATCH",
            issue_ep,
            headers,
            {"state": "closed", "state_reason": "completed"},
            timeout,
        )
        if not isinstance(closed, dict) or closed.get("state") != "closed":
            raise GitHubApiError(f"unexpected issue close response from {issue_ep}: {closed!r}")
        closed_issues.append(
            {
                "issue_number": issue_number,
                "html_url": closed.get("html_url") or issue.get("html_url"),
                "comment_url": comment.get("html_url") if isinstance(comment, dict) else None,
            }
        )

    return {
        "action": "closed",
        "closed_issues": closed_issues,
    }


def _load_optional_report(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"health report at {path} must be a JSON object")
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check live agents4bio.com health/freshness and report failures to a labelled GitHub issue."
    )
    parser.add_argument(
        "--site-url",
        default=DEFAULT_SITE_URL,
        help=f"Base URL of the deployed site (default: {DEFAULT_SITE_URL}).",
    )
    parser.add_argument(
        "--max-age-hours",
        type=float,
        default=DEFAULT_MAX_AGE_HOURS,
        help=f"Maximum allowed age of build timestamp in hours (default: {DEFAULT_MAX_AGE_HOURS}).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"HTTP request timeout in seconds (default: {DEFAULT_TIMEOUT}).",
    )
    parser.add_argument(
        "--built-index",
        default=None,
        help="Optional path to locally built _site_dist/index.html to verify key page links.",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Optional path to write the JSON health report.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--report-failure",
        action="store_true",
        help="Open or comment on an open site-health GitHub issue using GITHUB_TOKEN.",
    )
    mode_group.add_argument(
        "--close-on-recovery",
        action="store_true",
        help="Comment on and close open workflow-managed site-health GitHub issues using GITHUB_TOKEN.",
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="GitHub OWNER/REPO for --report-failure / --close-on-recovery (defaults to GITHUB_REPOSITORY).",
    )
    parser.add_argument(
        "--report-json",
        default=None,
        help="Optional JSON report path from a prior check run for --report-failure / --close-on-recovery.",
    )
    parser.add_argument(
        "--sha",
        default=os.environ.get("GITHUB_SHA", ""),
        help="Commit SHA on main to mention in the health issue.",
    )
    parser.add_argument(
        "--run-url",
        default="",
        help="Workflow run URL to mention in the health issue.",
    )
    args = parser.parse_args(argv)

    if args.report_failure or args.close_on_recovery:
        flag_name = "--report-failure" if args.report_failure else "--close-on-recovery"
        if not args.repo:
            raise SystemExit(f"error: {flag_name} requires --repo OWNER/REPO or GITHUB_REPOSITORY")
        token = os.environ.get("GITHUB_TOKEN", "")
        if not token.strip():
            raise SystemExit(f"error: {flag_name} requires GITHUB_TOKEN")
        report_path = Path(args.report_json) if args.report_json else None
        if args.report_failure:
            report_doc = _load_optional_report(report_path)
            result = open_or_update_health_issue(
                args.repo,
                token=token,
                report=report_doc,
                sha=args.sha or None,
                run_url=args.run_url or None,
                timeout=args.timeout,
            )
        else:
            report_doc = None
            if report_path is not None:
                if not report_path.is_file():
                    raise SystemExit(f"error: --close-on-recovery report not found: {report_path}")
                report_doc = _load_optional_report(report_path)
                if not isinstance(report_doc, dict) or report_doc.get("status") != "ok":
                    status_val = report_doc.get("status") if isinstance(report_doc, dict) else None
                    raise SystemExit(
                        f"error: refusing --close-on-recovery because report status is {status_val!r}, expected 'ok'"
                    )
            result = close_open_health_issues(
                args.repo,
                token=token,
                report=report_doc,
                sha=args.sha or None,
                run_url=args.run_url or None,
                timeout=args.timeout,
            )
        print(json.dumps(result))
        return 0

    built_index_path = Path(args.built_index) if args.built_index else None
    report = check_site_health(
        site_url=args.site_url,
        max_age_hours=args.max_age_hours,
        timeout=args.timeout,
        built_index=built_index_path,
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    print(json.dumps(report, indent=2))
    if report["status"] != "ok":
        for err in report["errors"]:
            print(f"error: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
