"""Points & leaderboard page (`/points/`) builders."""

from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path
import sys
from typing import Any

from markupsafe import Markup


def _load_sibling(stem: str) -> Any:
    target = Path(__file__).resolve().with_name(f"{stem}.py")
    resolved = target.resolve()
    pkg_name = f"web.{stem}"
    pkg_cached = sys.modules.get(pkg_name)
    if pkg_cached is not None:
        pfile = getattr(pkg_cached, "__file__", None)
        if pfile and Path(pfile).resolve() == resolved:
            return pkg_cached
    mod_key = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]
    mod_name = f"_a4b_web_{stem}_{mod_key}"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, target)
    if spec is None or spec.loader is None:
        raise ImportError(f"unable to load {target}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_sc = _load_sibling("site_common")
_contrib = _load_sibling("contributor_pages")
_gamification = _load_sibling("gamification")

LEADERBOARD_EXCLUDED_CONTRIBUTORS = _sc.LEADERBOARD_EXCLUDED_CONTRIBUTORS
_contributor_awards = _contrib._contributor_awards
_contributor_avatar_html = _sc._contributor_avatar_html
_contributor_link_html = _sc._contributor_link_html
_count_figure_papers = _sc._count_figure_papers
_plural = _sc._plural
_render_provenance_card = _sc._render_provenance_card
_render_staged_milestone_card = _sc._render_staged_milestone_card
e = _sc.e
render_template = _sc.render_template


def _leaderboard_rows(points_doc: dict[str, Any] | None) -> tuple[list[dict[str, Any]], int]:
    """Return leaderboard rows excluding maintainer accounts, plus the number excluded."""
    if points_doc is None:
        return [], 0
    all_rows = points_doc["rows"]
    kept = [
        r
        for r in all_rows
        if r["contributor"] is None or r["contributor"].casefold() not in LEADERBOARD_EXCLUDED_CONTRIBUTORS
    ]
    return kept, len(all_rows) - len(kept)


def _render_points_table_block(
    points_doc: dict[str, Any] | None,
    *,
    prefix: str = "",
    contributor_slugs: dict[str, str] | None = None,
    max_rows: int | None = None,
    rules_id: str | None = None,
    figure_counts_by_cf: dict[str, int] | None = None,
    led_domains_by_cf: dict[str, list[str]] | None = None,
    rolling_windows: dict[str, Any] | None = None,
    id_prefix: str = "lb",
    with_notes: bool = True,
    compact: bool = False,
    compact_claims: bool = False,
) -> str:
    """Render the one-sentence points rule, unverified caveat, and contributor table (or empty notice with no table).

    with_notes=False leaves out the points rule, the "Showing top N" line and the maintainer-omitted line.
    compact_claims=True (with compact=True and with_notes=False) shows Claims instead of Points, so rows
    only need contributor, papers and claims.
    """
    if compact_claims and (not compact or with_notes or rolling_windows is not None):
        raise ValueError("compact_claims requires compact=True, with_notes=False and no rolling_windows")
    id_attr = f' id="{e(rules_id)}"' if rules_id else ""
    if points_doc is None:
        return f"""
        <div{id_attr} class="progress-surface">
          <strong>Not available yet</strong> in this export folder (<span class="code-id">points.json</span> was not included in this export).
        </div>
        """

    rule_html = ""
    if with_notes:
        weights = points_doc["weights"]
        w_paper = int(weights["paper"])
        w_full_cov = int(weights["paper_full_coverage"])
        w_claim = int(weights["claim"])
        claim_divisor = int(points_doc["claim_divisor"])
        w_data_yaml = int(weights["data_yaml"])
        w_dataset_spec = int(weights["dataset_spec"])
        w_review = int(weights["review"])
        w_sample_audit = int(weights["sample_sheet_audit"])
        w_rerun = int(weights["rerun"])
        rule_html = (
            f'<p{id_attr} class="muted">'
            f'Each paper entry counts for {w_paper:,} {_plural(w_paper, "point")} base, plus '
            f'{w_full_cov:,} {_plural(w_full_cov, "point")} when trusted completeness verifies full coverage of all main figures and tables, plus '
            f'{w_claim:,} {_plural(w_claim, "point")} per {claim_divisor:,} accepted claims across all your papers (no per-paper cap). '
            f'Each Stage-1 <span class="code-id">data.yaml</span> backing at least one scored claim counts for {w_data_yaml:,} {_plural(w_data_yaml, "point")}, '
            f'and each Route B+C dataset spec counts for {w_dataset_spec:,} {_plural(w_dataset_spec, "point")}. '
            f'Each review counts for {w_review:,} {_plural(w_review, "point")}, or 0 if it missed its planted check. '
            f'Each independent sample-sheet audit counts for {w_sample_audit:,} {_plural(w_sample_audit, "point")}. '
            f'Each mechanical Stage-1 data rerun receipt counts for {w_rerun:,} {_plural(w_rerun, "point")} (compute credit). '
            f'Claims are not yet verified, so points count entries, not correctness.'
            f'</p>'
        )

    left_out_n = int(points_doc["counts"]["entries_left_out"])
    if left_out_n > 0:
        noun_verb = "legacy entry is" if left_out_n == 1 else "legacy entries are"
        left_out_html = (
            f'\n    <p class="muted" style="margin-top:var(--s-2);">'
            f"{left_out_n:,} {noun_verb} left out of this count.</p>"
        )
    else:
        left_out_html = ""

    all_rows, excluded_n = _leaderboard_rows(points_doc)
    maintainer_note = (
        '\n    <p class="muted" style="margin-top:var(--s-2);font-size:var(--text-sm);">'
        "Project maintainer entries are omitted from the leaderboard.</p>"
        if excluded_n > 0 and with_notes
        else ""
    )
    if not all_rows and excluded_n == 0:
        return f"""
        {rule_html}
        <div class="progress-surface">
          No paper entries are in the repository yet, so there are no contributor points to show.
        </div>{left_out_html}
        """

    if not all_rows:
        all_time_html = f"""
        <div class="progress-surface">
          No community contributor entries are on the leaderboard yet.
        </div>{maintainer_note}{left_out_html}
        """
    else:
        rows = all_rows[:max_rows] if max_rows is not None else all_rows
        truncated_note = ""
        if with_notes and max_rows is not None and len(all_rows) > max_rows:
            truncated_note = (
                f'\n    <p class="muted" style="margin-top:var(--s-2);font-size:var(--text-sm);">'
                f"Showing top {len(rows):,} of {len(all_rows):,} contributors.</p>"
            )

        has_dataset_specs = any(int(r.get("dataset_specs", 0)) > 0 for r in rows)
        has_sample_audits = any(int(r.get("sample_sheet_audits", 0)) > 0 for r in rows)

        body_rows = []
        for rank_idx, r in enumerate(rows, start=1):
            rank_cls = "rank-pill is-top3" if rank_idx <= 3 else "rank-pill"
            rank_html = f'<span class="{rank_cls}">#{rank_idx}</span>'
            if r["contributor"] is None:
                who_html = (
                    f'<span class="contributor-cell">{rank_html}'
                    f'<span class="avatar-circle" aria-hidden="true">?</span>'
                    f'<span class="muted">{e(r["contributor_label"])}</span></span>'
                )
            else:
                handle = r["contributor"]
                avatar_html = _contributor_avatar_html(handle, size=34)
                link_html = _contributor_link_html(handle, contributor_slugs, prefix=prefix)
                n_fig_papers = int((figure_counts_by_cf or {}).get(handle.casefold(), 0))
                row_domains = (led_domains_by_cf or {}).get(handle.casefold(), [])
                if compact:
                    award_badge = ""
                else:
                    n_earned = sum(
                        1
                        for aw in _contributor_awards(
                            int(r["papers"]),
                            int(r["points"]),
                            rank_idx,
                            n_figure_papers=n_fig_papers,
                            led_domains=row_domains,
                        )
                        if aw["earned"]
                    )
                    award_badge = f'<span class="award-count-pill">{n_earned:,} {_plural(n_earned, "award")}</span>'
                who_html = f'<span class="contributor-cell">{rank_html}{avatar_html}{link_html}{award_badge}</span>'

            if compact_claims:
                body_rows.append(
                    {"who_html": Markup(who_html), "papers": int(r["papers"]), "claims": int(r["claims"])}
                )
                continue
            body_rows.append(
                {
                    "who_html": Markup(who_html),
                    "papers": int(r["papers"]),
                    "full_coverage_papers": int(r["full_coverage_papers"]),
                    "claims": int(r["claims"]),
                    "data_yamls": int(r.get("data_yamls", 0)),
                    "dataset_specs": int(r.get("dataset_specs", 0)),
                    "reviews": int(r["reviews"]),
                    "sample_sheet_audits": int(r.get("sample_sheet_audits", 0)),
                    "reruns": int(r["reruns"]),
                    "points": int(r["points"]),
                }
            )

        all_time_html = render_template(
            "components/points_table.html",
            compact=compact,
            compact_claims=compact_claims,
            has_dataset_specs=has_dataset_specs,
            has_sample_audits=has_sample_audits,
            body_rows=body_rows,
            truncated_note=Markup(truncated_note),
            maintainer_note=Markup(maintainer_note),
            left_out_html=Markup(left_out_html),
        )

    if rolling_windows is None:
        return f"{rule_html}\n{all_time_html}"

    def _window_who_cell(handle: str, _rank_idx: int) -> str:
        return _contributor_avatar_html(handle, size=34) + _contributor_link_html(
            handle, contributor_slugs, prefix=prefix
        )

    tabbed_html = _gamification.render_rolling_leaderboard_tabs(
        all_time_html,
        rows_30d=rolling_windows.get("30d", []),
        rows_7d=rolling_windows.get("7d", []),
        git_available=bool(rolling_windows.get("git_available", False)),
        max_rows=max_rows,
        excluded_n=excluded_n,
        render_contributor_cell=_window_who_cell,
        id_prefix=id_prefix,
        compact=compact,
    )
    return f"{rule_html}\n{tabbed_html}"


def _render_points_hero(export: dict[str, Any], site_url: str) -> str:
    pts = export["points"]
    if pts is None or (
        pts["counts"]["papers"] == 0
        and pts["counts"].get("data_yamls", 0) == 0
        and pts["counts"].get("dataset_specs", 0) == 0
        and pts["counts"]["reviews"] == 0
        and pts["counts"].get("sample_sheet_audits", 0) == 0
        and pts["counts"]["reruns"] == 0
    ):
        sub = "Merged paper entries appear here with their paper, claim, and point totals."
    else:
        cnt = pts["counts"]
        parts = [f"{cnt['papers']:,} {_plural(cnt['papers'], 'paper')}", f"{cnt['claims']:,} {_plural(cnt['claims'], 'claim')}"]
        for key, word in (
            ("data_yamls", "data table"),
            ("dataset_specs", "dataset spec"),
            ("reviews", "review"),
            ("sample_sheet_audits", "sample-sheet audit"),
            ("reruns", "rerun"),
        ):
            n = int(cnt.get(key, 0))
            if n > 0:
                parts.append(f"{n:,} {_plural(n, word)}")
        joined = ", ".join(parts[:-1]) + (", and " if len(parts) > 2 else " and ") + parts[-1]
        sub = (
            f"{cnt['contributors']:,} {_plural(cnt['contributors'], 'contributor')} across {joined} "
            f"({cnt['points']:,} total {_plural(cnt['points'], 'point')})."
        )
    return render_template("points_hero.html", sub=sub)


def _render_points_accountability_section() -> str:
    """Surface Route B/C dataset specs, sample-sheet audits, blind second-pass audits, and mission walls on /points/."""
    return render_template("components/points_accountability.html")


def _render_points_body(
    export: dict[str, Any],
    built_at: str,
    contributor_slugs: dict[str, str] | None = None,
    *,
    papers_meta: dict[str, Any] | None = None,
    rolling_windows: dict[str, Any] | None = None,
    topic_leads: dict[str, Any] | None = None,
    global_insights: dict[str, Any] | None = None,
) -> str:
    n_p = int(export["counts"]["papers_in_export"])
    overall_meta = papers_meta.get("overall") if papers_meta else None
    by_cf = papers_meta.get("by_contributor_cf", {}) if papers_meta else {}
    figure_counts_by_cf = {
        cf: _count_figure_papers(cb["depth_counts"])
        for cf, cb in by_cf.items()
    }
    led_domains_by_cf = {
        cf: [
            it["label"]
            for it in items
            if it.get("role") == "Domain Lead" and isinstance(it.get("label"), str) and it["label"].strip()
        ]
        for cf, items in (topic_leads or {}).get("by_contributor_cf", {}).items()
    }
    points_table_html = _render_points_table_block(
        export["points"],
        prefix="../",
        contributor_slugs=contributor_slugs,
        rules_id="rules",
        figure_counts_by_cf=figure_counts_by_cf,
        led_domains_by_cf=led_domains_by_cf,
        rolling_windows=rolling_windows,
        id_prefix="points-lb",
    )
    topic_leads_html = _gamification.render_topic_leads_section(
        topic_leads,
        render_contributor_link=lambda h: _contributor_link_html(h, contributor_slugs, prefix="../"),
    )
    showdown_html = _gamification.render_agent_model_showdown_section(
        _gamification.compute_agent_model_showdown(papers_meta, export)
    )
    cross_paper_html = _gamification.render_notable_cross_paper_section(global_insights)
    return render_template(
        "points_body.html",
        points_table_html=Markup(points_table_html),
        topic_leads_html=Markup(topic_leads_html),
        showdown_html=Markup(showdown_html),
        cross_paper_html=Markup(cross_paper_html),
        accountability_html=Markup(_render_points_accountability_section()),
        milestone_card_html=Markup(_render_staged_milestone_card(n_p)),
        provenance_card_html=Markup(_render_provenance_card(overall_meta)),
    )
