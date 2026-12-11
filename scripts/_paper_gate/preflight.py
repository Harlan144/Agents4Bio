"""Stdlib-only approval comment preflight and per-account pushbound rate/concurrency checks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import sys
from typing import Any

from _paper_gate.common import (
    ACTIVE_RUN_STATUSES,
    APPROVE_RE,
    COMMENT_TRIGGER_MAX_PER_ACTOR_PER_HOUR,
    GATE_CONCURRENCY_WINDOW_MINUTES,
    GateError,
    GitHubAPI,
    MAX_CONCURRENT_GATES_PER_AUTHOR,
    PUSH_RUNS_PER_PAGE,
    PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR,
    SHA_RE,
    TRIGGER_RATE_WINDOW_HOURS,
    _RUN_PR_RE,
    _is_ghost_user,
    _parse_iso_utc,
    validate_login,
)
from _paper_gate.validation import parse_approval_comment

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
    tracker = getattr(api, "tracker", None)
    if tracker is not None:
        tracker.set_papers_count(0)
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



def run_preflight(
    api: GitHubAPI,
    pr_number: int,
    comment_id: int,
    *,
    owner_login: str | None = None,
    event_payload: dict[str, Any] | None = None,
) -> bool:
    """Fast stdlib-only check on issue_comment before checking out or installing anything."""
    if hasattr(api, "set_paper_context"):
        api.set_paper_context(f"PR#{pr_number}")
    tracker = getattr(api, "tracker", None)
    if tracker is not None:
        tracker.set_papers_count(1)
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

