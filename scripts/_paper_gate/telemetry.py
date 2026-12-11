#!/usr/bin/env python3
"""Stdlib-only GitHub API rate-limit and content-write telemetry (KAN-292)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Mapping
import urllib.error
import urllib.request

USER_AGENT = "Python-urllib/3"
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
DEFAULT_TIMEOUT_S = 15.0
MAX_TRACKED_RESOURCES = 32
MAX_TRACKED_METHODS = 16
MAX_TRACKED_STATUS_CODES = 32
MAX_TRACKED_PAPERS = 1000
_JOB_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class TelemetryError(RuntimeError):
    """Raised when rate-limit telemetry cannot be collected or written."""


def _parse_nonneg_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    text = str(value).strip()
    if not text.isascii() or not text.isdigit() or len(text) > 18:
        return None
    return int(text)


def _header_get(headers: Mapping[str, str], target_name: str) -> str | None:
    target_lower = target_name.lower()
    if hasattr(headers, "get"):
        val = headers.get(target_name)
        if val is not None:
            return str(val)
    for key, val in headers.items():
        if str(key).lower() == target_lower:
            return str(val)
    return None


def parse_rate_limit_headers(headers: Mapping[str, str] | None) -> dict[str, Any]:
    """Extract X-RateLimit-* fields case-insensitively from HTTP response headers."""
    if not headers:
        return {"resource": None, "used": None, "remaining": None, "limit": None, "reset": None}
    raw_resource = _header_get(headers, "X-RateLimit-Resource")
    resource = raw_resource.strip().lower()[:64] if isinstance(raw_resource, str) and raw_resource.strip() else None
    return {
        "resource": resource,
        "used": _parse_nonneg_int(_header_get(headers, "X-RateLimit-Used")),
        "remaining": _parse_nonneg_int(_header_get(headers, "X-RateLimit-Remaining")),
        "limit": _parse_nonneg_int(_header_get(headers, "X-RateLimit-Limit")),
        "reset": _parse_nonneg_int(_header_get(headers, "X-RateLimit-Reset")),
    }


def _has_rate_limit_values(obs: Mapping[str, Any] | None) -> bool:
    if not obs:
        return False
    return any(obs.get(k) is not None for k in ("used", "remaining", "limit", "reset"))


def compute_rate_limit_delta(
    before: Mapping[str, Any] | None,
    after: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Compute non-negative rate-limit usage delta, handling reset-window wraparound safely."""
    b = before or {}
    a = after or {}
    used_before = _parse_nonneg_int(b.get("used"))
    used_after = _parse_nonneg_int(a.get("used"))
    rem_before = _parse_nonneg_int(b.get("remaining"))
    rem_after = _parse_nonneg_int(a.get("remaining"))
    limit_before = _parse_nonneg_int(b.get("limit"))
    limit_after = _parse_nonneg_int(a.get("limit"))
    reset_before = _parse_nonneg_int(b.get("reset"))
    reset_after = _parse_nonneg_int(a.get("reset"))

    wraparound = False
    if reset_before is not None and reset_after is not None and reset_after > reset_before:
        wraparound = True
    elif used_before is not None and used_after is not None and used_after < used_before:
        wraparound = True
    elif rem_before is not None and rem_after is not None and rem_after > rem_before:
        wraparound = True

    used_delta: int | None = None
    remaining_delta: int | None = None
    if not wraparound:
        if used_before is not None and used_after is not None:
            used_delta = max(0, used_after - used_before)
        if rem_before is not None and rem_after is not None:
            remaining_delta = max(0, rem_before - rem_after)
        if used_delta is not None:
            rate_limit_used_delta = used_delta
        elif remaining_delta is not None:
            rate_limit_used_delta = remaining_delta
        else:
            rate_limit_used_delta = 0
    else:
        if used_after is not None:
            used_delta = max(0, used_after)
        elif limit_after is not None and rem_after is not None:
            used_delta = max(0, limit_after - rem_after)
        remaining_delta = 0 if (rem_before is not None and rem_after is not None) else None
        rate_limit_used_delta = used_delta if used_delta is not None else 0

    return {
        "used_before": used_before,
        "used_after": used_after,
        "remaining_before": rem_before,
        "remaining_after": rem_after,
        "limit_before": limit_before,
        "limit_after": limit_after,
        "reset_before": reset_before,
        "reset_after": reset_after,
        "used_delta": used_delta,
        "remaining_delta": remaining_delta,
        "rate_limit_used_delta": max(0, rate_limit_used_delta),
        "reset_wraparound": wraparound,
    }


def _compact_obs(obs: Mapping[str, Any]) -> dict[str, int | None]:
    return {
        "used": _parse_nonneg_int(obs.get("used")),
        "remaining": _parse_nonneg_int(obs.get("remaining")),
        "limit": _parse_nonneg_int(obs.get("limit")),
        "reset": _parse_nonneg_int(obs.get("reset")),
    }


def _safe_divide(num: int | float, denom: int) -> float | None:
    if denom <= 0:
        return None
    return round(float(num) / float(denom), 3)


class RateLimitTracker:
    """Bounded-memory tracker for GitHub API calls, content writes, and rate-limit headers."""

    def __init__(self, job_name: str = "job") -> None:
        self.job_name = _validate_job_name(job_name)
        self.api_calls = 0
        self.content_writes = 0
        self.http_writes = 0
        self.git_writes = 0
        self.papers_count = 0
        self.methods: dict[str, int] = {}
        self.status_codes: dict[str, int] = {}
        self.resources: dict[str, dict[str, Any]] = {}
        self.per_paper: dict[str, dict[str, int]] = {}
        self.per_paper_truncated = False

    def set_papers_count(self, count: int) -> None:
        self.papers_count = max(0, int(count))

    def record_paper(self, paper_id: str | None) -> None:
        if not paper_id:
            return
        key = str(paper_id).strip()[:128]
        if not key:
            return
        if key not in self.per_paper:
            if len(self.per_paper) >= MAX_TRACKED_PAPERS:
                self.per_paper_truncated = True
                return
            self.per_paper[key] = {"api_calls": 0, "content_writes": 0}

    def rekey_paper(self, old_id: str | None, new_id: str | None) -> None:
        if not old_id or not new_id or old_id == new_id:
            return
        old_key = str(old_id).strip()[:128]
        new_key = str(new_id).strip()[:128]
        if not old_key or not new_key or old_key not in self.per_paper:
            return
        old_stats = self.per_paper.pop(old_key)
        self.record_paper(new_key)
        if new_key in self.per_paper:
            self.per_paper[new_key]["api_calls"] += old_stats.get("api_calls", 0)
            self.per_paper[new_key]["content_writes"] += old_stats.get("content_writes", 0)

    def record_http_call(
        self,
        method: str,
        headers: Mapping[str, str] | None = None,
        *,
        status_code: int | None = None,
        paper_id: str | None = None,
        is_write: bool | None = None,
    ) -> None:
        norm_method = (method or "GET").strip().upper()[:16] or "GET"
        self.api_calls += 1
        if norm_method in self.methods or len(self.methods) < MAX_TRACKED_METHODS:
            self.methods[norm_method] = self.methods.get(norm_method, 0) + 1
        if status_code is not None and not isinstance(status_code, bool):
            code_key = str(int(status_code))
            if code_key in self.status_codes or len(self.status_codes) < MAX_TRACKED_STATUS_CODES:
                self.status_codes[code_key] = self.status_codes.get(code_key, 0) + 1

        write = (norm_method in WRITE_METHODS) if is_write is None else bool(is_write)
        if write:
            self.http_writes += 1
            self.content_writes += 1

        if paper_id:
            self.record_paper(paper_id)
            key = str(paper_id).strip()[:128]
            if key in self.per_paper:
                self.per_paper[key]["api_calls"] += 1
                if write:
                    self.per_paper[key]["content_writes"] += 1

        parsed = parse_rate_limit_headers(headers)
        if _has_rate_limit_values(parsed):
            res_name = parsed["resource"] or "unknown"
            if res_name not in self.resources and len(self.resources) >= MAX_TRACKED_RESOURCES:
                return
            obs = _compact_obs(parsed)
            entry = self.resources.get(res_name)
            if entry is None:
                self.resources[res_name] = {
                    "observations": 1,
                    "first": obs,
                    "last": obs,
                    "step_used_delta": 0,
                    "step_wraparounds": 0,
                }
            else:
                step = compute_rate_limit_delta(entry["last"], obs)
                entry["observations"] += 1
                entry["step_used_delta"] += step["rate_limit_used_delta"]
                if step["reset_wraparound"]:
                    entry["step_wraparounds"] += 1
                entry["last"] = obs

    def record_git_write(self, count: int = 1, *, paper_id: str | None = None) -> None:
        n = max(0, int(count))
        if n <= 0:
            return
        self.git_writes += n
        self.content_writes += n
        if paper_id:
            self.record_paper(paper_id)
            key = str(paper_id).strip()[:128]
            if key in self.per_paper:
                self.per_paper[key]["content_writes"] += n

    def to_dict(self) -> dict[str, Any]:
        resources_out: dict[str, dict[str, Any]] = {}
        total_used_delta = 0
        total_rem_delta = 0
        saw_rem_delta = False
        any_wrap = False

        for res_name, entry in sorted(self.resources.items()):
            first = entry["first"]
            last = entry["last"]
            delta = compute_rate_limit_delta(first, last)
            step_delta = int(entry.get("step_used_delta") or 0)
            wraparounds = int(entry.get("step_wraparounds") or 0)
            wrap = bool(delta["reset_wraparound"] or wraparounds > 0)
            used_delta = max(delta["rate_limit_used_delta"], step_delta) if wrap else delta["rate_limit_used_delta"]
            resources_out[res_name] = {
                "observations": int(entry["observations"]),
                **delta,
                "step_used_delta": step_delta,
                "step_wraparounds": wraparounds,
                "rate_limit_used_delta": used_delta,
                "reset_wraparound": wrap,
                "first": first,
                "last": last,
            }
            total_used_delta += used_delta
            if delta["remaining_delta"] is not None:
                total_rem_delta += delta["remaining_delta"]
                saw_rem_delta = True
            if wrap:
                any_wrap = True

        papers_count = max(0, self.papers_count)
        return {
            "schema_version": 1,
            "job": self.job_name,
            "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "api_calls": self.api_calls,
            "content_writes": self.content_writes,
            "http_writes": self.http_writes,
            "git_writes": self.git_writes,
            "rate_limit_used_delta": total_used_delta,
            "remaining_delta": total_rem_delta if saw_rem_delta else None,
            "reset_wraparound": any_wrap,
            "papers_count": papers_count,
            "calls_per_paper": _safe_divide(self.api_calls, papers_count),
            "content_writes_per_paper": _safe_divide(self.content_writes, papers_count),
            "rate_limit_used_per_paper": _safe_divide(total_used_delta, papers_count),
            "methods": dict(sorted(self.methods.items())),
            "status_codes": dict(sorted(self.status_codes.items())),
            "resources": resources_out,
            "per_paper": dict(sorted(self.per_paper.items())),
            "per_paper_truncated": self.per_paper_truncated,
        }


def _validate_job_name(job_name: str) -> str:
    if not isinstance(job_name, str) or not _JOB_NAME_RE.fullmatch(job_name):
        raise TelemetryError(f"invalid telemetry job name: {job_name!r}")
    return job_name


def fetch_rate_limit_snapshot(
    token: str | None = None,
    *,
    base_url: str = "https://api.github.com",
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Query GET /rate_limit with generic User-Agent and return normalized per-resource usage."""
    url = f"{base_url.rstrip('/')}/rate_limit"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            payload = json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except (http.client.HTTPException, OSError, UnicodeDecodeError):
            err_body = ""
        raise TelemetryError(f"GET /rate_limit failed with HTTP {exc.code}: {err_body[:300]}") from exc
    except (http.client.HTTPException, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TelemetryError(f"GET /rate_limit failed: {exc}") from exc

    resources: dict[str, dict[str, int | None]] = {}
    if isinstance(payload, dict) and isinstance(payload.get("resources"), dict):
        for res_name, item in payload["resources"].items():
            if not isinstance(res_name, str) or not isinstance(item, dict):
                continue
            key = res_name.strip().lower()[:64]
            if not key or len(resources) >= MAX_TRACKED_RESOURCES:
                continue
            resources[key] = _compact_obs(item)
    if not resources:
        parsed = parse_rate_limit_headers(resp_headers)
        if _has_rate_limit_values(parsed):
            resources[parsed["resource"] or "core"] = _compact_obs(parsed)

    return {
        "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "resources": resources,
        "header_rate_limit": parse_rate_limit_headers(resp_headers),
    }


def _load_json_dict(path: Path, label: str) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TelemetryError(f"could not read {label} ({path}): {exc}") from exc
    if not isinstance(data, dict):
        raise TelemetryError(f"{label} ({path}) must be a JSON object")
    return data


def combine_job_metrics(
    *,
    job_name: str,
    pre_snapshot: Mapping[str, Any] | None = None,
    post_snapshot: Mapping[str, Any] | None = None,
    inproc_metrics: Mapping[str, Any] | None = None,
    papers_count_override: int | None = None,
    extra_writes: int = 0,
    snapshot_errors: list[str] | None = None,
) -> dict[str, Any]:
    """Merge pre/post /rate_limit snapshots with in-process call & content-write metrics.

    ``rate_limit_used_delta`` reflects the shared repository GITHUB_TOKEN quota across
    concurrent jobs (upper bound); use ``api_calls`` and ``content_writes`` (plus
    ``extra_writes`` for external CLI writes) for per-job and per-paper accounting.
    """
    job = _validate_job_name(job_name)
    inproc = dict(inproc_metrics or {})
    pre_res = dict((pre_snapshot or {}).get("resources") or {})
    post_res = dict((post_snapshot or {}).get("resources") or {})
    inproc_res = dict(inproc.get("resources") or {})

    all_res_names = sorted(set(pre_res) | set(post_res) | set(inproc_res))[:MAX_TRACKED_RESOURCES]
    merged_res: dict[str, dict[str, Any]] = {}
    total_used_delta = 0
    total_rem_delta = 0
    saw_rem_delta = False
    any_wrap = False

    for res_name in all_res_names:
        inproc_entry = inproc_res.get(res_name) if isinstance(inproc_res.get(res_name), Mapping) else {}
        first = inproc_entry.get("first")
        last = inproc_entry.get("last")
        before = pre_res.get(res_name) if isinstance(pre_res.get(res_name), Mapping) else first
        after = post_res.get(res_name) if isinstance(post_res.get(res_name), Mapping) else last
        delta = compute_rate_limit_delta(before, after)

        step_delta = int(inproc_entry.get("step_used_delta") or 0)
        step_wraps = int(inproc_entry.get("step_wraparounds") or 0)
        wrap = bool(delta["reset_wraparound"] or step_wraps > 0)

        used_delta = delta["rate_limit_used_delta"]
        if wrap and inproc_entry and first is not None and last is not None:
            pre_to_first = compute_rate_limit_delta(before, first)["rate_limit_used_delta"] if pre_res.get(res_name) else 0
            last_to_post = compute_rate_limit_delta(last, after)["rate_limit_used_delta"] if post_res.get(res_name) else 0
            used_delta = max(used_delta, pre_to_first + step_delta + last_to_post)

        if used_delta == 0 and not pre_res.get(res_name) and not post_res.get(res_name) and not inproc_entry:
            continue

        merged_res[res_name] = {
            "observations": int(inproc_entry.get("observations") or 0),
            **delta,
            "step_used_delta": step_delta,
            "step_wraparounds": step_wraps,
            "rate_limit_used_delta": used_delta,
            "reset_wraparound": wrap,
        }
        # Only count non-empty resource deltas toward the job total.
        if used_delta > 0 or res_name == "core" or res_name in inproc_res:
            total_used_delta += used_delta
            if delta["remaining_delta"] is not None:
                total_rem_delta += delta["remaining_delta"]
                saw_rem_delta = True
            if wrap:
                any_wrap = True

    api_calls = int(inproc.get("api_calls") or 0)
    http_writes = int(inproc.get("http_writes") or 0)
    git_writes = int(inproc.get("git_writes") or 0)
    extra_w = max(0, int(extra_writes))
    content_writes = int(inproc.get("content_writes") or (http_writes + git_writes)) + extra_w

    if papers_count_override is not None:
        papers_count = max(0, int(papers_count_override))
    else:
        papers_count = max(0, int(inproc.get("papers_count") or 0))

    per_paper = dict(inproc.get("per_paper") or {})
    if papers_count == 0 and per_paper:
        papers_count = len(per_paper)

    errors = [str(e) for e in (snapshot_errors or []) if e]
    out: dict[str, Any] = {
        "schema_version": 1,
        "status": "partial" if errors else "ok",
        "job": job,
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "api_calls": api_calls,
        "content_writes": content_writes,
        "http_writes": http_writes,
        "git_writes": git_writes,
        "extra_writes": extra_w,
        "rate_limit_used_delta": total_used_delta,
        "remaining_delta": total_rem_delta if saw_rem_delta else None,
        "reset_wraparound": any_wrap,
        "papers_count": papers_count,
        "calls_per_paper": _safe_divide(api_calls, papers_count),
        "content_writes_per_paper": _safe_divide(content_writes, papers_count),
        "rate_limit_used_per_paper": _safe_divide(total_used_delta, papers_count),
        "methods": dict(inproc.get("methods") or {}),
        "status_codes": dict(inproc.get("status_codes") or {}),
        "resources": merged_res,
        "per_paper": per_paper,
        "per_paper_truncated": bool(inproc.get("per_paper_truncated")),
    }
    if errors:
        out["snapshot_errors"] = errors
    return out


def _fmt_ratio(val: float | None) -> str:
    if val is None:
        return "n/a"
    return f"{val:.2f}"


def _fmt_opt_int(val: Any) -> str:
    return "-" if val is None else str(val)


def format_step_summary(metrics: Mapping[str, Any]) -> str:
    """Render a compact Markdown telemetry table for $GITHUB_STEP_SUMMARY."""
    job = str(metrics.get("job") or "job")
    api_calls = int(metrics.get("api_calls") or 0)
    content_writes = int(metrics.get("content_writes") or 0)
    http_writes = int(metrics.get("http_writes") or 0)
    git_writes = int(metrics.get("git_writes") or 0)
    extra_writes = int(metrics.get("extra_writes") or 0)
    used_delta = int(metrics.get("rate_limit_used_delta") or 0)
    rem_delta = metrics.get("remaining_delta")
    wrap = bool(metrics.get("reset_wraparound"))
    papers_count = int(metrics.get("papers_count") or 0)

    lines = [
        f"### GitHub API Rate-Limit Telemetry (`{job}`)",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| API calls (counted) | {api_calls} |",
        f"| Content writes | {content_writes} (http={http_writes}, git={git_writes}, extra={extra_writes}) |",
        f"| Rate-limit used delta (headers) | {used_delta} |",
        f"| Remaining delta | {_fmt_opt_int(rem_delta)} |",
        f"| Reset wraparound | {'yes' if wrap else 'no'} |",
        f"| Papers count | {papers_count} |",
        f"| Calls per paper | {_fmt_ratio(metrics.get('calls_per_paper'))} |",
        f"| Content writes per paper | {_fmt_ratio(metrics.get('content_writes_per_paper'))} |",
        f"| Rate-limit used per paper | {_fmt_ratio(metrics.get('rate_limit_used_per_paper'))} |",
    ]

    resources = metrics.get("resources")
    if isinstance(resources, Mapping) and resources:
        lines.extend([
            "",
            "| Resource | Used Before | Used After | Remaining Before | Remaining After | Used Delta | Wraparound |",
            "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
        ])
        for res_name, info in sorted(resources.items()):
            if not isinstance(info, Mapping):
                continue
            # Skip zero-activity secondary resources to keep job summaries crisp.
            if (
                res_name != "core"
                and int(info.get("rate_limit_used_delta") or 0) == 0
                and int(info.get("observations") or 0) == 0
            ):
                continue
            lines.append(
                f"| `{res_name}` | {_fmt_opt_int(info.get('used_before'))} | "
                f"{_fmt_opt_int(info.get('used_after'))} | {_fmt_opt_int(info.get('remaining_before'))} | "
                f"{_fmt_opt_int(info.get('remaining_after'))} | {int(info.get('rate_limit_used_delta') or 0)} | "
                f"{'yes' if info.get('reset_wraparound') else 'no'} |"
            )

    per_paper = metrics.get("per_paper")
    if isinstance(per_paper, Mapping) and per_paper:
        lines.extend([
            "",
            "| Paper | API calls | Content writes |",
            "| --- | ---: | ---: |",
        ])
        items = sorted(per_paper.items())
        for paper_id, pstats in items[:25]:
            if not isinstance(pstats, Mapping):
                continue
            lines.append(
                f"| `{paper_id}` | {int(pstats.get('api_calls') or 0)} | {int(pstats.get('content_writes') or 0)} |"
            )
        if len(items) > 25:
            lines.append(f"| _({len(items) - 25} more)_ | - | - |")

    errors = metrics.get("snapshot_errors")
    if isinstance(errors, list) and errors:
        lines.extend(["", f"> Snapshot warnings: {'; '.join(str(e) for e in errors)}"])

    lines.append("")
    return "\n".join(lines)


def append_step_summary(metrics: Mapping[str, Any], summary_path: str | Path | None = None) -> bool:
    """Append rendered telemetry Markdown to $GITHUB_STEP_SUMMARY when configured (no-op otherwise)."""
    target = summary_path if summary_path is not None else os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return False
    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = format_step_summary(metrics)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(rendered)
    return True


def write_metrics_json(metrics: Mapping[str, Any], out_path: str | Path) -> Path:
    """Write telemetry JSON cleanly to disk."""
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(metrics, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def flush_tracker_outputs(
    tracker: RateLimitTracker,
    *,
    metrics_out: str | Path | None = None,
    summary_path: str | Path | None = None,
) -> dict[str, Any]:
    """Serialize tracker, optionally write JSON artifact, and append $GITHUB_STEP_SUMMARY unless deferred."""
    try:
        metrics = tracker.to_dict()
    except (OSError, TelemetryError, TypeError, ValueError) as exc:
        print(f"::warning::rate-limit telemetry serialization failed ({exc})", file=sys.stderr)
        return {}
    if metrics_out:
        try:
            write_metrics_json(metrics, metrics_out)
        except (OSError, TelemetryError, TypeError, ValueError) as exc:
            print(f"::warning::rate-limit metrics write failed ({exc})", file=sys.stderr)
    if os.environ.get("A4B_TELEMETRY_DEFER_SUMMARY") != "1":
        try:
            append_step_summary(metrics, summary_path=summary_path)
        except (OSError, TelemetryError, TypeError, ValueError) as exc:
            print(f"::warning::rate-limit summary append failed ({exc})", file=sys.stderr)
    return metrics


def _write_github_env(env_path: str | Path, values: Mapping[str, str]) -> None:
    path = Path(env_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for key, val in values.items():
            if "\n" in val or "\r" in val or "<<" in val:
                raise TelemetryError(f"unsafe GITHUB_ENV value for {key!r}")
            fh.write(f"{key}={val}\n")


def _read_papers_count_file(path: Path) -> int | None:
    if not path.is_file():
        return None
    data = _load_json_dict(path, "papers count file")
    for key in ("paper_count", "papers_count"):
        if key in data:
            val = _parse_nonneg_int(data[key])
            if val is None:
                raise TelemetryError(f"invalid {key!r} in {path}: {data[key]!r}")
            return val
    raise TelemetryError(f"{path} missing 'paper_count' or 'papers_count'")


def _read_extra_writes_file(path: Path) -> int:
    if not path.is_file():
        return 0
    total = 0
    for raw_ln in path.read_text(encoding="utf-8").splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        val = _parse_nonneg_int(ln)
        if val is None:
            raise TelemetryError(f"invalid extra writes line in {path}: {ln!r}")
        total += val
    return total


def _load_optional_input(
    loader: Any,
    *,
    allow_error: bool,
    errors: list[str],
    prefix: str,
    warn_suffix: str,
    default: Any = None,
) -> tuple[Any, bool]:
    try:
        return loader(), True
    except (OSError, UnicodeDecodeError, TelemetryError) as exc:
        if not allow_error:
            print(f"::error::{exc}", file=sys.stderr)
            return default, False
        print(f"::warning::{exc}; {warn_suffix}", file=sys.stderr)
        errors.append(f"{prefix}: {exc}")
        return default, True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="telemetry.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_snap = sub.add_parser("snapshot")
    p_snap.add_argument("--phase", required=True, choices=("pre", "post"))
    p_snap.add_argument("--job", required=True)
    p_snap.add_argument("--out", type=Path, required=True)
    p_snap.add_argument("--inproc-out", type=Path, default=None)
    p_snap.add_argument("--github-env", default=None)
    p_snap.add_argument("--base-url", default="https://api.github.com")
    p_snap.add_argument("--allow-snapshot-error", action="store_true")

    p_fin = sub.add_parser("finalize")
    p_fin.add_argument("--job", required=True)
    p_fin.add_argument("--pre", type=Path, default=None)
    p_fin.add_argument("--inproc", type=Path, default=None)
    p_fin.add_argument("--out", type=Path, required=True)
    p_fin.add_argument("--papers-count", type=int, default=None)
    p_fin.add_argument("--papers-count-file", type=Path, default=None)
    p_fin.add_argument("--extra-writes-file", type=Path, default=None)
    p_fin.add_argument("--summary-path", default=None)
    p_fin.add_argument("--base-url", default="https://api.github.com")
    p_fin.add_argument("--no-summary", action="store_true")
    p_fin.add_argument("--allow-snapshot-error", action="store_true")

    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None

    if args.cmd == "snapshot":
        _validate_job_name(args.job)
        snapshot: dict[str, Any]
        try:
            snapshot = fetch_rate_limit_snapshot(token=token, base_url=args.base_url)
        except TelemetryError as exc:
            if not args.allow_snapshot_error:
                print(f"::error::{exc}", file=sys.stderr)
                return 1
            print(f"::warning::rate-limit {args.phase} snapshot failed ({exc}); recording partial telemetry", file=sys.stderr)
            snapshot = {
                "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "resources": {},
                "error": str(exc),
            }
        snapshot["phase"] = args.phase
        snapshot["job"] = args.job
        try:
            write_metrics_json(snapshot, args.out)
            if args.github_env:
                env_vars: dict[str, str] = {"A4B_TELEMETRY_DEFER_SUMMARY": "1"}
                if args.inproc_out:
                    env_vars["A4B_METRICS_OUT"] = str(args.inproc_out)
                _write_github_env(args.github_env, env_vars)
        except (OSError, TelemetryError) as exc:
            if not args.allow_snapshot_error:
                print(f"::error::{exc}", file=sys.stderr)
                return 1
            print(f"::warning::rate-limit snapshot ({args.phase}) output write failed ({exc})", file=sys.stderr)
        return 0

    if args.cmd == "finalize":
        _validate_job_name(args.job)
        errors: list[str] = []

        pre_snap: dict[str, Any] | None = None
        if args.pre is not None:
            if args.pre.is_file():
                pre_snap, ok = _load_optional_input(
                    lambda: _load_json_dict(args.pre, "pre snapshot"),
                    allow_error=args.allow_snapshot_error,
                    errors=errors,
                    prefix="pre",
                    warn_suffix="recording partial telemetry",
                )
                if not ok:
                    return 1
                if pre_snap and pre_snap.get("error"):
                    errors.append(f"pre: {pre_snap['error']}")
            else:
                errors.append(f"pre snapshot missing ({args.pre})")

        post_snap: dict[str, Any] | None = None
        try:
            post_snap = fetch_rate_limit_snapshot(token=token, base_url=args.base_url)
        except TelemetryError as exc:
            if not args.allow_snapshot_error:
                print(f"::error::{exc}", file=sys.stderr)
                return 1
            print(f"::warning::rate-limit post snapshot failed ({exc}); recording partial telemetry", file=sys.stderr)
            errors.append(f"post: {exc}")

        inproc_data: dict[str, Any] | None = None
        if args.inproc is not None and args.inproc.is_file():
            inproc_data, ok = _load_optional_input(
                lambda: _load_json_dict(args.inproc, "in-process metrics"),
                allow_error=args.allow_snapshot_error,
                errors=errors,
                prefix="inproc",
                warn_suffix="omitting in-process metrics",
            )
            if not ok:
                return 1

        papers_override = args.papers_count
        if papers_override is None and args.papers_count_file is not None:
            papers_override, ok = _load_optional_input(
                lambda: _read_papers_count_file(args.papers_count_file),
                allow_error=args.allow_snapshot_error,
                errors=errors,
                prefix="papers_count",
                warn_suffix="omitting papers count override",
            )
            if not ok:
                return 1

        extra_writes = 0
        if args.extra_writes_file:
            extra_writes, ok = _load_optional_input(
                lambda: _read_extra_writes_file(args.extra_writes_file),
                allow_error=args.allow_snapshot_error,
                errors=errors,
                prefix="extra_writes",
                warn_suffix="omitting extra writes",
                default=0,
            )
            if not ok:
                return 1

        metrics = combine_job_metrics(
            job_name=args.job,
            pre_snapshot=pre_snap,
            post_snapshot=post_snap,
            inproc_metrics=inproc_data,
            papers_count_override=papers_override,
            extra_writes=extra_writes,
            snapshot_errors=errors,
        )
        try:
            write_metrics_json(metrics, args.out)
            if not args.no_summary:
                append_step_summary(metrics, summary_path=args.summary_path)
        except (OSError, TelemetryError) as exc:
            if not args.allow_snapshot_error:
                print(f"::error::{exc}", file=sys.stderr)
                return 1
            print(f"::warning::rate-limit finalize output write failed ({exc})", file=sys.stderr)
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
