"""Stdlib-only sticky comment rendering, queued comment/job handling, and PR label reporting."""

from __future__ import annotations

from datetime import datetime, timezone
import math
import os
from pathlib import Path
import re
import sys
from typing import Any

from _paper_gate.common import (
    APP_BOT_ID,
    APP_BOT_LOGIN,
    BACKPRESSURE_LABEL,
    BACKTICK_RUN_RE,
    BODY_HASH_RE,
    BOT_PR_NUMBER_RE,
    FAILED_LABEL,
    GATE_LABELS,
    GITHUB_ACTIONS_BOT_ID,
    GITHUB_ACTIONS_BOT_LOGIN,
    GateError,
    GitHubAPI,
    MAX_COMMENT_CHARS,
    MAX_INT_TEXT,
    MAX_OPEN_FAILING_OR_DRAFT_PRS,
    MENTION_RE,
    MERGE_STATUS_403,
    MERGE_STATUS_ALREADY,
    MERGE_STATUS_BACKPRESSURE,
    MERGE_STATUS_DUP,
    MERGE_STATUS_PARTIAL,
    MERGE_STATUS_STALE,
    NEED_OWNER_SUBTYPES,
    PAPER_VERDICTS,
    PMCID_RE,
    RETRY_STATUSES,
    SHA_RE,
    STICKY_MARKER,
    VALID_VERDICTS,
    _parse_iso_utc,
    _sanitize_merge_detail,
    decode_summary,
    validate_output_token,
    validate_pmcid,
    validate_sha,
)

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


_TABLE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_FOOTER_MODE_RE = re.compile(r"^[a-z_]+$")


def _parse_pmcid_set(raw: Any) -> set[str]:
    if isinstance(raw, str):
        tokens = [tok.strip() for tok in re.split(r"[\s,]+", raw.strip()) if tok.strip()]
    elif isinstance(raw, (list, tuple, set)):
        tokens = [str(tok).strip() for tok in raw if str(tok).strip()]
    else:
        return set()
    return {tok for tok in tokens if PMCID_RE.fullmatch(tok)}


def _safe_table_token(raw: Any, *, allowed: tuple[str, ...] | None = None, fallback: str = "-") -> str:
    if allowed is not None:
        return raw if isinstance(raw, str) and raw in allowed else fallback
    if not isinstance(raw, str):
        return fallback
    cleaned = _TABLE_TOKEN_RE.sub("_", raw.strip()).strip("_")
    return cleaned[:48] if cleaned else fallback


def _format_batch_completeness_note(comp: Any) -> str | None:
    if not isinstance(comp, dict) or comp.get("status") != "checked":
        return None
    n_claims = _coerce_summary_int(comp.get("n_claims"))
    n_figs = _coerce_summary_int(comp.get("n_figures"))
    n_tables = _coerce_summary_int(comp.get("n_tables"))
    word_count = _coerce_summary_int(comp.get("word_count"))
    return f"{n_claims} claims, {n_figs} figs, {n_tables} tables (~{word_count:,} words)"


def _format_batch_notes(
    r_verdict: str,
    r_subtype: str | None,
    r_comp: Any,
    *,
    is_merged: bool,
    is_dropped: bool,
    stale_checker: bool,
    bot_pr_number: int | None,
    merge_sha: str | None,
) -> str:
    """Format the Markdown table Notes cell strictly from the fixed static vocabulary."""
    if stale_checker and r_verdict == "pass":
        return "stale checker on main; queued for re-gate"
    if is_dropped:
        return "dropped at merge re-verify (see details below)"
    if r_verdict == "already_merged":
        return "already merged on main"
    if r_verdict == "fail":
        return "validation failed (see details below)"
    if r_verdict == "not_checked":
        return "transient fetch/timeout; queued for auto-retry"
    if r_verdict == "need_owner":
        safe_sub = _safe_table_token(r_subtype, allowed=NEED_OWNER_SUBTYPES, fallback="owner_flag")
        return f"{safe_sub} (see details below)"
    comp_note = _format_batch_completeness_note(r_comp)
    if is_merged:
        if bot_pr_number is not None and merge_sha:
            m_note = f"merged (PR #{bot_pr_number}, `{merge_sha[:12]}`)"
        elif merge_sha:
            m_note = f"merged (`{merge_sha[:12]}`)"
        else:
            m_note = "merged"
        return f"{m_note}; {comp_note}" if comp_note else m_note
    return comp_note if comp_note else "passed checks"


def _render_batch_sticky_comment(verdict: str, checked_sha: str, summary: dict[str, Any]) -> str:
    raw_results = summary.get("results")
    results_list = sorted(
        [r for r in raw_results if isinstance(r, dict)] if isinstance(raw_results, list) else [],
        key=lambda r: (str(r.get("pmcid") or ""), str(r.get("folder") or "")),
    )
    mode = str(summary.get("mode") or "batch")
    footer_mode = mode if _FOOTER_MODE_RE.fullmatch(mode) else "batch"
    raw_body_hash = summary.get("body_hash")
    body_hash = raw_body_hash if isinstance(raw_body_hash, str) and BODY_HASH_RE.fullmatch(raw_body_hash) else None
    merged = summary.get("merged") is True
    merge_403 = summary.get("merge_403") is True
    worker_status = summary.get("worker_status")
    behind_main = summary.get("behind_main") is True or worker_status == "behind_main"
    stale_checker = summary.get("stale_checker") is True
    stale_base = summary.get("stale_base") is True or worker_status == "stale_base"
    no_passed_verdict = summary.get("no_passed_verdict") is True or worker_status == "no_passed_verdict"
    stale_main_sha = summary.get("stale_main_sha")
    pr_number = summary.get("pr_number")
    pr_arg = str(pr_number) if isinstance(pr_number, int) and not isinstance(pr_number, bool) and pr_number > 0 else "<pr-number>"

    dropped_set = _parse_pmcid_set(summary.get("dropped_pmcids"))
    merged_set = _parse_pmcid_set(summary.get("merged_pmcids"))
    if not merged_set and verdict == "merge" and merged:
        merged_set = {
            str(r.get("pmcid"))
            for r in results_list
            if isinstance(r.get("pmcid"), str) and PMCID_RE.fullmatch(r["pmcid"]) and r.get("verdict") == "pass" and r["pmcid"] not in dropped_set
        }

    raw_bot_pr = summary.get("bot_pr_number")
    bot_pr_num: int | None = None
    if isinstance(raw_bot_pr, int) and not isinstance(raw_bot_pr, bool) and 1 <= raw_bot_pr <= 999_999_999:
        bot_pr_num = raw_bot_pr
    elif isinstance(raw_bot_pr, str) and BOT_PR_NUMBER_RE.fullmatch(raw_bot_pr) and raw_bot_pr != "":
        bot_pr_num = int(raw_bot_pr)

    raw_merge_sha = summary.get("merge_sha")
    merge_sha = raw_merge_sha if isinstance(raw_merge_sha, str) and SHA_RE.fullmatch(raw_merge_sha) else None

    dropped_reasons_map = summary.get("dropped_reasons") if isinstance(summary.get("dropped_reasons"), dict) else {}

    n_total = len(results_list)
    n_pass = 0
    n_fail = 0
    n_nc = 0
    n_owner = 0
    n_am = 0
    n_merged = 0
    n_dropped = 0
    any_unmerged_not_checked = False

    table_rows: list[str] = [
        "| Paper | Type | Verdict | Notes |",
        "|---|---|---|---|",
    ]
    detail_items: list[tuple[str, str, list[str]]] = []

    for r in results_list:
        raw_pmcid = r.get("pmcid")
        safe_pmcid = raw_pmcid if isinstance(raw_pmcid, str) and PMCID_RE.fullmatch(raw_pmcid) else _safe_table_token(r.get("folder"), fallback="unknown")
        safe_kind = _safe_table_token(r.get("kind"), fallback="entry")
        r_verdict = _safe_table_token(r.get("verdict"), allowed=PAPER_VERDICTS, fallback="fail")
        r_subtype = r.get("subtype") if isinstance(r.get("subtype"), str) else None
        is_dropped = safe_pmcid in dropped_set
        is_merged = (safe_pmcid in merged_set) and not is_dropped

        if r_verdict == "pass":
            n_pass += 1
        elif r_verdict == "fail":
            n_fail += 1
        elif r_verdict == "not_checked":
            n_nc += 1
            if not is_merged:
                any_unmerged_not_checked = True
        elif r_verdict == "need_owner":
            n_owner += 1
        elif r_verdict == "already_merged":
            n_am += 1
        if is_merged:
            n_merged += 1
        if is_dropped:
            n_dropped += 1

        notes = _format_batch_notes(
            r_verdict,
            r_subtype,
            r.get("completeness"),
            is_merged=is_merged,
            is_dropped=is_dropped,
            stale_checker=stale_checker,
            bot_pr_number=bot_pr_num,
            merge_sha=merge_sha,
        )
        table_rows.append(f"| `{safe_pmcid}` | `{safe_kind}` | `{r_verdict}` | {notes} |")

        if r_verdict != "pass" or is_dropped:
            row_reasons = [str(x) for x in (r.get("reasons") or []) if str(x)]
            if is_dropped and safe_pmcid in dropped_reasons_map:
                extra_dr = dropped_reasons_map[safe_pmcid]
                if isinstance(extra_dr, list):
                    row_reasons.extend(str(x) for x in extra_dr if str(x))
                elif isinstance(extra_dr, str) and extra_dr:
                    row_reasons.append(extra_dr)
            if row_reasons:
                detail_items.append((safe_pmcid, "dropped" if is_dropped else r_verdict, row_reasons))

    if n_total == 0:
        if summary.get("backpressure") is True:
            headline = f"**Batch paper gate held: open PR cap reached** (`{checked_sha[:12]}`)."
        else:
            headline = f"**Batch paper gate: {verdict}** (`{checked_sha[:12]}`)."
    else:
        summary_bits: list[str] = []
        if n_am == n_total:
            summary_bits.append(f"{n_total}/{n_total} already merged")
        elif n_merged > 0:
            if n_dropped == 0 and n_merged == n_pass:
                summary_bits.append(f"{n_pass}/{n_total} passed (merged)")
            else:
                summary_bits.append(f"{n_pass}/{n_total} passed ({n_merged} merged)")
        else:
            summary_bits.append(f"{n_pass}/{n_total} passed")
        if n_dropped > 0:
            summary_bits.append(f"{n_dropped} dropped at merge")
        if n_fail > 0:
            summary_bits.append(f"{n_fail} failed")
        if n_nc > 0:
            summary_bits.append(f"{n_nc} not checked")
        if n_owner > 0:
            summary_bits.append(f"{n_owner} needs owner")
        if n_am > 0 and n_am != n_total:
            summary_bits.append(f"{n_am} already merged")
        headline = f"**Batch paper gate: {', '.join(summary_bits)}** (`{checked_sha[:12]}`)."

    prefix_parts = [STICKY_MARKER, headline]
    if n_total > 0:
        prefix_parts.append("\n".join(table_rows))

    suffix_parts: list[str] = []
    if summary.get("post_merge_failed"):
        suffix_parts.append("Note: post-merge verification reported a failure; see details below.")
    if merge_403:
        suffix_parts.append(
            f"To update this branch with `main`, run `gh pr update-branch {pr_arg}` or press **Update branch** "
            "on GitHub; the paper gate will re-run automatically once updated. "
            "(HTTP 403 on merge is commonly caused by a fork branch behind `main` across workflow changes, "
            "though 403 can also have other causes such as branch protection or permissions.)"
        )
    elif behind_main:
        suffix_parts.append(
            f"This branch is behind `main`. Run `gh pr update-branch {pr_arg}` or press **Update branch** "
            "on GitHub; the paper gate will re-run automatically once updated."
        )
    if stale_checker or stale_base or no_passed_verdict:
        if stale_checker:
            suffix_parts.append(
                "Main updated in checker, schema, or workflow files since this pull request was checked; "
                "a fresh paper gate check is queued automatically."
            )
        elif stale_base:
            suffix_parts.append(
                "Main updated in an overlapping paper or path (or this branch fell behind main) since this pull request "
                "was checked; a fresh paper gate check is queued automatically."
            )
        else:
            suffix_parts.append(
                "No usable paper gate verdict artifact was found for this commit (e.g., expired or outside the run window); "
                "a fresh paper gate check is queued automatically."
            )
        if isinstance(stale_main_sha, str) and SHA_RE.fullmatch(stale_main_sha):
            suffix_parts.append(f"<!-- a4b-stale-main: {stale_main_sha} -->")
    if any_unmerged_not_checked or summary.get("not_checked"):
        suffix_parts.append(
            "If Europe PMC was temporarily unavailable or a check timed out, the gate retries automatically "
            "(up to 2 retries per 24 hours; retries reset after 24 hours), or close and reopen this pull request to re-run now."
        )
    elif summary.get("retry_status") in RETRY_STATUSES and not merge_403:
        suffix_parts.append(
            "The merge step did not finish for a reason outside this pull request, such as another merge landing first. "
            "The gate retries automatically (up to 2 retries per 24 hours); no action is needed."
        )
    if summary.get("backpressure") is True:
        suffix_parts.append(
            f"This contributor has reached the limit of {MAX_OPEN_FAILING_OR_DRAFT_PRS} other open failing or draft "
            "pull requests (existing pull requests are not closed automatically). Fix or close existing open "
            "failing/draft pull requests, then push a new commit or reopen this pull request to re-run."
        )
    if summary.get("pages_dispatch_failed"):
        suffix_parts.append("Note: automatic site rebuild dispatch failed; the scheduled rebuild will pick up this entry.")

    footer_bits = [f"mode: {footer_mode}", f"sha: {checked_sha}"]
    if body_hash:
        footer_bits.append(f"body: {body_hash}")
    retry_status = "not_checked" if (any_unmerged_not_checked or summary.get("not_checked")) else summary.get("retry_status")
    if merge_403:
        footer_bits.append(f"status: {MERGE_STATUS_403}")
    elif behind_main:
        footer_bits.append("status: behind_main")
    elif stale_checker:
        footer_bits.append(f"status: {MERGE_STATUS_STALE}")
    elif stale_base:
        footer_bits.append("status: stale_base")
    elif no_passed_verdict:
        footer_bits.append("status: no_passed_verdict")
    elif summary.get("backpressure") is True:
        footer_bits.append(f"status: {MERGE_STATUS_BACKPRESSURE}")
    elif retry_status in RETRY_STATUSES:
        footer_bits.append(f"status: {retry_status}")
    elif isinstance(worker_status, str) and worker_status in ("merge_conflict", "verification_failed", MERGE_STATUS_DUP):
        footer_bits.append(f"status: {worker_status}")
    elif summary.get("merge_status") in (MERGE_STATUS_PARTIAL, MERGE_STATUS_ALREADY):
        footer_bits.append(f"status: {summary['merge_status']}")
    footer = "_" + " · ".join(footer_bits) + "_"
    suffix_parts.append(footer)

    top_reasons = [str(r) for r in (summary.get("reasons") or []) if str(r)]
    if len(results_list) == 1 and detail_items:
        r0_reasons = set(detail_items[0][2])
        top_reasons = [r for r in top_reasons if r not in r0_reasons]
    if top_reasons:
        safe_pr_verdict = _safe_table_token(verdict, allowed=VALID_VERDICTS, fallback="fail")
        detail_items.append(("PR", safe_pr_verdict, top_reasons))

    prefix_text = "\n\n".join(prefix_parts)
    suffix_text = "\n\n".join(suffix_parts)
    detail_blocks: list[str] = []

    if detail_items:
        remaining = MAX_COMMENT_CHARS - len(prefix_text) - len(suffix_text) - 8
        n_items = len(detail_items)
        if remaining > 0 and n_items > 0:
            per_paper_budget = max(400, remaining // n_items)
            if per_paper_budget * n_items > remaining:
                per_paper_budget = max(1, remaining // n_items)
            trunc_marker = "\n...(truncated)"
            for d_pmcid, d_verdict, d_reasons in detail_items:
                heading = f"**`{d_pmcid}` ({d_verdict}):**"
                raw_text = "\n".join(f"- {_break_mentions(r)}" for r in d_reasons)
                candidate = raw_text
                fence = _safe_fence(candidate)
                wrapper_len = len(heading) + 1 + len(fence) + len("text\n") + 1 + len(fence) + 2
                text_budget = per_paper_budget - wrapper_len
                if text_budget <= 0 or len(candidate) > text_budget:
                    min_wrapper = len(heading) + 1 + 3 + len("text\n") + 1 + 3 + 2
                    hi = min(len(raw_text), max(0, per_paper_budget - min_wrapper))
                    while hi > 0:
                        if hi < len(raw_text):
                            candidate = (
                                raw_text[: hi - len(trunc_marker)] + trunc_marker
                                if hi > len(trunc_marker)
                                else raw_text[:hi]
                            )
                        else:
                            candidate = raw_text
                        fence = _safe_fence(candidate)
                        wrapper_len = len(heading) + 1 + len(fence) + len("text\n") + 1 + len(fence) + 2
                        text_budget = per_paper_budget - wrapper_len
                        if text_budget > 0 and len(candidate) <= text_budget:
                            break
                        if text_budget > 0:
                            hi = min(hi - 1, text_budget)
                        else:
                            hi //= 2
                    else:
                        text_budget = 0
                if text_budget > 0:
                    detail_blocks.append(f"{heading}\n{fence}text\n{candidate}\n{fence}")
                else:
                    detail_blocks.append(f"{heading} ...(truncated)")

    parts = [prefix_text, *detail_blocks, suffix_text]
    body = "\n\n".join(parts)
    if len(body) > MAX_COMMENT_CHARS:
        keep = max(0, MAX_COMMENT_CHARS - len(footer) - len("\n\n...(truncated)\n\n"))
        body = body[:keep] + "\n\n...(truncated)\n\n" + footer
    return body


def render_sticky_comment(verdict: str, pmcid: str, checked_sha: str, summary: dict[str, Any]) -> str:
    """Render a hardened sticky comment with safe fencing, broken @-mentions, and anchored footer."""
    mode = summary.get("mode") or "entry"
    raw_results = summary.get("results")
    results_list = [r for r in raw_results if isinstance(r, dict)] if isinstance(raw_results, list) else []
    is_batch = (
        mode == "batch"
        or verdict == "partial_merge"
        or len(results_list) > 1
        or bool(summary.get("merged_pmcids"))
        or bool(summary.get("dropped_pmcids"))
    )
    if is_batch:
        return _render_batch_sticky_comment(verdict, checked_sha, summary)

    reasons = [str(r) for r in (summary.get("reasons") or [])]
    merged = summary.get("merged") is True
    raw_body_hash = summary.get("body_hash")
    body_hash = raw_body_hash if isinstance(raw_body_hash, str) and BODY_HASH_RE.fullmatch(raw_body_hash) else None
    merge_403 = summary.get("merge_403") is True
    worker_status = summary.get("worker_status")
    behind_main = summary.get("behind_main") is True or worker_status == "behind_main"
    stale_checker = summary.get("stale_checker") is True
    stale_base = summary.get("stale_base") is True or worker_status == "stale_base"
    no_passed_verdict = summary.get("no_passed_verdict") is True or worker_status == "no_passed_verdict"
    stale_main_sha = summary.get("stale_main_sha")
    pr_number = summary.get("pr_number")
    pr_arg = str(pr_number) if isinstance(pr_number, int) and not isinstance(pr_number, bool) and pr_number > 0 else "<pr-number>"

    target_id = pmcid or str(summary.get("dataset_id") or "")
    target_label = target_id or "entry"
    raw_bot_pr = summary.get("bot_pr_number")
    bot_pr_num: int | None = None
    if isinstance(raw_bot_pr, int) and not isinstance(raw_bot_pr, bool) and 1 <= raw_bot_pr <= 999_999_999:
        bot_pr_num = raw_bot_pr
    elif isinstance(raw_bot_pr, str) and BOT_PR_NUMBER_RE.fullmatch(raw_bot_pr) and raw_bot_pr != "":
        bot_pr_num = int(raw_bot_pr)
    raw_merge_sha = summary.get("merge_sha")
    merge_sha = raw_merge_sha if isinstance(raw_merge_sha, str) and SHA_RE.fullmatch(raw_merge_sha) else None
    if verdict == "merge" and summary.get("post_merge_failed"):
        headline = f"**Merged, but post-merge check failed** (`{target_label}`, `{checked_sha[:12]}`)."
    elif verdict == "merge" and merged:
        if bot_pr_num is not None and merge_sha:
            headline = f"**Paper gate passed and merged** (`{target_label}`, `{checked_sha[:12]}` via bot PR #{bot_pr_num}, `{merge_sha[:12]}`)."
        elif merge_sha:
            headline = f"**Paper gate passed and merged** (`{target_label}`, `{checked_sha[:12]}`, `{merge_sha[:12]}`)."
        else:
            headline = f"**Paper gate passed and merged** (`{target_label}`, `{checked_sha[:12]}`)."
    elif verdict == "merge":
        headline = f"**Paper gate passed** (`{target_label}`, `{checked_sha[:12]}`)."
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
        headline = f"**Needs owner review** (`{target_id or 'paper entry'}`, `{checked_sha[:12]}`)."
    elif behind_main:
        headline = f"**Branch behind main** (`{target_id or 'pull request'}`, `{checked_sha[:12]}`)."
    elif stale_checker or stale_base:
        headline = f"**Paper gate stale against main** (`{target_id or 'pull request'}`, `{checked_sha[:12]}`)."
    elif no_passed_verdict:
        headline = f"**Paper gate re-check queued** (`{target_id or 'pull request'}`, `{checked_sha[:12]}`)."
    elif summary.get("backpressure") is True:
        headline = f"**Paper gate held: open PR cap reached** (`{target_id or 'pull request'}`, `{checked_sha[:12]}`)."
    else:
        headline = f"**Paper gate failed** (`{target_id or 'pull request'}`, `{checked_sha[:12]}`)."

    prefix_parts = [STICKY_MARKER, headline]
    suffix_parts: list[str] = []
    if merge_403:
        suffix_parts.append(
            f"To update this branch with `main`, run `gh pr update-branch {pr_arg}` or press **Update branch** "
            "on GitHub; the paper gate will re-run automatically once updated. "
            "(HTTP 403 on merge is commonly caused by a fork branch behind `main` across workflow changes, "
            "though 403 can also have other causes such as branch protection or permissions.)"
        )
    elif behind_main:
        suffix_parts.append(
            f"This branch is behind `main`. Run `gh pr update-branch {pr_arg}` or press **Update branch** "
            "on GitHub; the paper gate will re-run automatically once updated."
        )
    if stale_checker or stale_base or no_passed_verdict:
        if stale_checker:
            suffix_parts.append(
                "Main updated in checker, schema, or workflow files since this pull request was checked; "
                "a fresh paper gate check is queued automatically."
            )
        elif stale_base:
            suffix_parts.append(
                "Main updated in an overlapping paper or path (or this branch fell behind main) since this pull request "
                "was checked; a fresh paper gate check is queued automatically."
            )
        else:
            suffix_parts.append(
                "No usable paper gate verdict artifact was found for this commit (e.g., expired or outside the run window); "
                "a fresh paper gate check is queued automatically."
            )
        if isinstance(stale_main_sha, str) and SHA_RE.fullmatch(stale_main_sha):
            suffix_parts.append(f"<!-- a4b-stale-main: {stale_main_sha} -->")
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
    if summary.get("backpressure") is True:
        suffix_parts.append(
            f"This contributor has reached the limit of {MAX_OPEN_FAILING_OR_DRAFT_PRS} other open failing or draft "
            "pull requests (existing pull requests are not closed automatically). Fix or close existing open "
            "failing/draft pull requests, then push a new commit or reopen this pull request to re-run."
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
    elif behind_main:
        footer_bits.append("status: behind_main")
    elif stale_checker:
        footer_bits.append(f"status: {MERGE_STATUS_STALE}")
    elif stale_base:
        footer_bits.append("status: stale_base")
    elif no_passed_verdict:
        footer_bits.append("status: no_passed_verdict")
    elif summary.get("backpressure") is True:
        footer_bits.append(f"status: {MERGE_STATUS_BACKPRESSURE}")
    elif retry_status in RETRY_STATUSES:
        footer_bits.append(f"status: {retry_status}")
    elif isinstance(worker_status, str) and worker_status in ("merge_conflict", "verification_failed", MERGE_STATUS_DUP):
        footer_bits.append(f"status: {worker_status}")
    elif summary.get("merge_status") in (MERGE_STATUS_PARTIAL, MERGE_STATUS_ALREADY):
        footer_bits.append(f"status: {summary['merge_status']}")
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
    if not (
        isinstance(user, dict)
        and user.get("type") == "Bot"
        and isinstance(comment.get("body"), str)
        and isinstance(comment.get("id"), int)
    ):
        return False
    uid = user.get("id")
    login = user.get("login")
    if isinstance(uid, bool) or not isinstance(uid, int):
        return False
    return (
        (uid == GITHUB_ACTIONS_BOT_ID and login == GITHUB_ACTIONS_BOT_LOGIN)
        or (uid == APP_BOT_ID and login == APP_BOT_LOGIN)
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
    if hasattr(api, "set_paper_context"):
        api.set_paper_context(f"PR#{pr_number}")
    tracker = getattr(api, "tracker", None)
    if tracker is not None:
        tracker.set_papers_count(1)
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



def _is_transient_fail_summary(summary: dict[str, Any]) -> bool:
    return bool(
        summary.get("merge_403")
        or summary.get("behind_main")
        or summary.get("worker_status") in ("behind_main", "stale_base", "no_passed_verdict")
        or summary.get("stale_checker")
        or summary.get("stale_base")
        or summary.get("no_passed_verdict")
        or summary.get("not_checked")
        or summary.get("retry_status") in RETRY_STATUSES
    )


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
    merged_pmcids: str = "",
    dropped_pmcids: str = "",
    bot_pr_number: str = "",
    merge_sha: str = "",
) -> None:
    """Update labels and sticky comment for the checked head SHA."""
    validate_output_token("verdict", verdict)
    validate_sha(checked_sha)
    if pmcid:
        validate_pmcid(pmcid)
    if merged_pmcids:
        validate_output_token("merged_pmcids", merged_pmcids)
    if dropped_pmcids:
        validate_output_token("dropped_pmcids", dropped_pmcids)
    if bot_pr_number:
        validate_output_token("bot_pr_number", bot_pr_number)
    if merge_sha:
        validate_output_token("merge_sha", merge_sha)
    if verdict == "tooling":
        return

    summary = decode_summary(summary_b64)
    summary.setdefault("pr_number", pr_number)
    if merged_pmcids:
        summary["merged_pmcids"] = merged_pmcids
    if dropped_pmcids:
        summary["dropped_pmcids"] = dropped_pmcids
    if bot_pr_number:
        summary["bot_pr_number"] = int(bot_pr_number)
    if merge_sha:
        summary["merge_sha"] = merge_sha

    raw_results = summary.get("results")
    results_list = [r for r in raw_results if isinstance(r, dict)] if isinstance(raw_results, list) else []
    batch_size = _coerce_summary_int(summary.get("batch_size"), 0)
    if batch_size <= 0 and results_list:
        batch_size = len(results_list)
    if batch_size <= 0 and pmcid:
        batch_size = 1

    if hasattr(api, "set_paper_context"):
        api.set_paper_context(pmcid or f"PR#{pr_number}")
    tracker = getattr(api, "tracker", None)
    if tracker is not None:
        tracker.set_papers_count(batch_size)

    pr = api.get_pr(pr_number)
    current_head = (pr.get("head") or {}).get("sha")
    if pr.get("state") == "open" and current_head != checked_sha:
        return

    effective_verdict = verdict
    pr_is_merged = bool(pr.get("merged") or pr.get("merged_at"))
    is_batch = (
        summary.get("mode") == "batch"
        or verdict == "partial_merge"
        or len(results_list) > 1
        or bool(summary.get("merged_pmcids"))
        or bool(summary.get("dropped_pmcids"))
    )

    if verdict in ("merge", "partial_merge"):
        if merge_result == "success":
            summary["merged"] = True
            if merge_status in (MERGE_STATUS_PARTIAL, MERGE_STATUS_ALREADY):
                summary["merge_status"] = merge_status
            if pages_dispatched == "false" and merge_status != MERGE_STATUS_ALREADY:
                summary["pages_dispatch_failed"] = True
        elif merge_result and merge_result != "skipped":
            if pr_is_merged or merge_status in (MERGE_STATUS_PARTIAL, MERGE_STATUS_ALREADY):
                summary["merged"] = True
                summary["post_merge_failed"] = True
                if merge_status == MERGE_STATUS_DUP:
                    summary["worker_status"] = MERGE_STATUS_DUP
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
            elif merge_status == MERGE_STATUS_STALE:
                effective_verdict = "fail"
                summary["stale_checker"] = True
            else:
                effective_verdict = "fail"
                summary["retry_status"] = "merge_cancelled" if merge_result == "cancelled" else "merge_failed"
                summary.setdefault("reasons", []).append(f"merge job did not succeed (result={merge_result})")

    merged_set = _parse_pmcid_set(summary.get("merged_pmcids"))
    dropped_set = _parse_pmcid_set(summary.get("dropped_pmcids"))
    if not merged_set and effective_verdict == "merge" and summary.get("merged") is True and not is_batch:
        if pmcid:
            merged_set = {pmcid}
    if not merged_set and effective_verdict == "merge" and merge_result == "success" and results_list:
        merged_set = {
            str(r.get("pmcid"))
            for r in results_list
            if isinstance(r.get("pmcid"), str) and PMCID_RE.fullmatch(r["pmcid"]) and r.get("verdict") == "pass" and r["pmcid"] not in dropped_set
        }

    if tracker is not None and hasattr(tracker, "set_batch_telemetry"):
        tracker.set_batch_telemetry(batch_size=batch_size, merged_count=len(merged_set))

    desired_labels: set[str]
    if not is_batch and effective_verdict != "partial_merge":
        if effective_verdict == "fail":
            if summary.get("backpressure") is True:
                single_label: str | None = BACKPRESSURE_LABEL
            elif _is_transient_fail_summary(summary):
                single_label = None
            else:
                single_label = FAILED_LABEL
        else:
            single_label = {
                "merge": "checked",
                "suggest": "suggestion",
                "flag": "needs-owner",
            }[effective_verdict]
        if pr_is_merged and merge_status == MERGE_STATUS_DUP:
            single_label = "needs-owner"
        desired_labels = {single_label} if single_label else set()
    else:
        any_unmerged_need_owner = any(
            r.get("verdict") == "need_owner" and r.get("pmcid") not in merged_set
            for r in results_list
        )
        non_am_pmcids = {
            str(r.get("pmcid"))
            for r in results_list
            if r.get("verdict") != "already_merged" and r.get("pmcid")
        }
        if merge_result != "" or merged_set or dropped_set:
            if merged_set and non_am_pmcids.issubset(merged_set) and merge_status != MERGE_STATUS_DUP:
                desired_labels = {"checked"}
            elif merged_set:
                desired_labels = {"partial-merge"}
                if any_unmerged_need_owner or merge_status == MERGE_STATUS_DUP:
                    desired_labels.add("needs-owner")
            elif merge_status == MERGE_STATUS_ALREADY and not non_am_pmcids:
                desired_labels = {"checked"}
            else:
                desired_labels = {"needs-owner"} if (any_unmerged_need_owner or merge_status == MERGE_STATUS_DUP) else set()
                if effective_verdict == "fail" and not _is_transient_fail_summary(summary):
                    desired_labels.add(BACKPRESSURE_LABEL if summary.get("backpressure") is True else FAILED_LABEL)
        else:
            if effective_verdict == "merge":
                desired_labels = {"checked"}
            elif effective_verdict == "partial_merge":
                desired_labels = {"partial-merge"}
                if any_unmerged_need_owner:
                    desired_labels.add("needs-owner")
            elif effective_verdict == "suggest":
                desired_labels = {"suggestion"}
            elif effective_verdict == "flag":
                desired_labels = {"needs-owner"}
            else:
                if summary.get("backpressure") is True:
                    desired_labels = {BACKPRESSURE_LABEL}
                else:
                    desired_labels = {"needs-owner"} if any_unmerged_need_owner else set()
                    if not _is_transient_fail_summary(summary):
                        desired_labels.add(FAILED_LABEL)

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

    tracker = getattr(api, "tracker", None)
    label_warnings: list[str] = []

    def _warn_label(msg: str) -> None:
        print(f"::warning::{msg}", file=sys.stderr)
        label_warnings.append(msg)
        if tracker is not None and hasattr(tracker, "record_warning"):
            tracker.record_warning(msg)

    existing_labels: set[str] | None = None
    try:
        existing_labels = set(api.list_issue_labels(pr_number))
    except GateError as exc:
        _warn_label(f"PR #{pr_number}: could not list labels: {exc}")

    if existing_labels is not None:
        for lb in GATE_LABELS:
            if lb in existing_labels and lb not in desired_labels:
                try:
                    api.remove_label(pr_number, lb)
                except GateError as exc:
                    _warn_label(f"PR #{pr_number}: could not remove label {lb}: {exc}")
        to_add = [lb for lb in GATE_LABELS if lb in desired_labels and lb not in existing_labels]
        if to_add:
            try:
                api.add_labels(pr_number, to_add)
            except GateError as exc:
                if len(to_add) > 1:
                    for lb in to_add:
                        try:
                            api.add_labels(pr_number, [lb])
                        except GateError as item_exc:
                            _warn_label(f"PR #{pr_number}: could not add label {lb}: {item_exc}")
                else:
                    _warn_label(f"PR #{pr_number}: could not add label {to_add[0]}: {exc}")

    if existing_labels is None or QUEUED_LABEL in existing_labels:
        try:
            api.remove_label(pr_number, QUEUED_LABEL)
        except GateError as exc:
            _warn_label(f"PR #{pr_number}: could not remove the {QUEUED_LABEL} label: {exc}")

    if label_warnings and (tracker is None or not hasattr(tracker, "record_warning")):
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            try:
                path = Path(summary_path)
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write("\n> Label warnings: " + "; ".join(label_warnings) + "\n")
            except OSError as exc:
                print(f"::warning::PR #{pr_number}: could not append label warnings to step summary: {exc}", file=sys.stderr)

