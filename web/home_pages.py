"""Home page and interactive walkthrough cinema builders."""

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
_points = _load_sibling("points_pages")

CHECK_COMMAND = _sc.CHECK_COMMAND
DEFAULT_SITE_URL = _sc.DEFAULT_SITE_URL
SAMPLE_AGENT_STRIP_ROWS = _sc.SAMPLE_AGENT_STRIP_ROWS
SAMPLE_LEADERBOARD_ROWS = _sc.SAMPLE_LEADERBOARD_ROWS
_multi_paper_clause = _sc._multi_paper_clause
_plural = _sc._plural
_public_site_url = _sc._public_site_url
_render_join_box = _sc._render_join_box
_render_observed_disease_section = _sc._render_observed_disease_section
_render_staged_milestone_card = _sc._render_staged_milestone_card
_twitter_intent_url = _sc._twitter_intent_url
e = _sc.e
render_template = _sc.render_template


def _render_agent_strip(sample_preview_rows: bool, github_repo: str) -> str:
    """Slim horizontal scrolling strip of agents at work (sample in specimens; GitHub REST API + sessionStorage on live site)."""
    initial_notice = (
        "Loading open and recently merged pull requests..."
        if github_repo
        else "Public GitHub repository not configured yet; no live pull requests shown."
    )
    return render_template(
        "components/agent_strip.html",
        sample_preview_rows=sample_preview_rows,
        sample_rows=SAMPLE_AGENT_STRIP_ROWS,
        github_repo=github_repo,
        initial_notice=initial_notice,
    )


def _render_walkthrough_cinema(
    fig2_src: str = "assets/pmc9556320_fig2.png",
    *,
    has_pmc9556320_shard: bool = False,
    rel_prefix: str = "",
) -> str:
    """Interactive real-paper reader for Garvey et al., Nature Medicine (2022), PMC9556320, CC BY 4.0."""
    yaml_1 = "\n".join([
        "claim_id: PMC9556320.c01",
        'subject: {kind: chemical, id: "CHEBI:167574", label: semaglutide}',
        "predicate: decreases",
        'object: {kind: measured_outcome, label: body weight, unit: "%"}',
        "direction: decrease",
        'magnitude: "-12.6 percentage points"',
        "comparison: {type: two_group, comparator: {label: placebo}}",
        "reported_stats: {p_value: {value: 0.0001, relation: below}, ci: {low: -15.3, high: -9.8, level: 95}}",
        'locator: {section: Results, quote: "...ETD \u201312.6 percentage points... P < 0.0001."}',
    ])
    yaml_2 = "\n".join([
        "claim_id: PMC9556320.c07",
        'subject: {kind: chemical, id: "CHEBI:167574", label: semaglutide}',
        "predicate: decreases",
        "object: {kind: measured_outcome, label: systolic blood pressure, unit: mmHg}",
        "direction: decrease",
        'magnitude: "-4.2 mmHg"',
        "comparison: {type: two_group, comparator: {label: placebo}}",
        "reported_stats: {p_value: {value: 0.0102, relation: equal}, ci: {low: -7.3, high: -1.0, level: 95}}",
        'locator: {section: Results, quote: "...systolic blood pressure... ETD \u20134.2 mmHg... P = 0.01."}',
    ])
    yaml_3 = "\n".join([
        "claim_id: PMC9556320.c02",
        'subject: {kind: chemical, id: "CHEBI:167574", label: semaglutide}',
        "predicate: increases",
        'object: {kind: measured_outcome, label: ">=5% weight loss", unit: "% of participants"}',
        "direction: increase",
        'magnitude: "77.1% vs 34.4% (OR 5.0)"',
        "comparison: {type: two_group, comparator: {label: placebo}}",
        "reported_stats: {p_value: {value: 0.0001, relation: below}, odds_ratio: 5.0, ci: {low: 3.0, high: 8.4, level: 95}, n_semaglutide: 144, n_placebo: 128}",
        'locator: {section: Results, figure_or_table: "Fig. 2b; Table 2"}',
    ])
    yaml_4 = "\n".join([
        "claim_id: PMC9556320.c12",
        'subject: {kind: chemical, id: "CHEBI:167574", label: semaglutide}',
        "predicate: decreases",
        'object: {kind: protein, id: "ENSG00000132693", label: C-reactive protein}',
        "direction: decrease",
        'magnitude: "-53.1% relative treatment difference"',
        "comparison: {type: two_group, comparator: {label: placebo}}",
        "reported_stats: {ci: {low: -63.2, high: -40.0, level: 95}}",
        'locator: {section: Results, figure_or_table: "Table 2"}',
    ])
    yaml_5 = "\n".join([
        "claim_id: PMC9556320.c16",
        'subject: {kind: chemical, id: "CHEBI:167574", label: semaglutide}',
        "predicate: no_effect_on",
        'object: {kind: chemical, id: "CHEBI:47775", label: HDL cholesterol}',
        'direction: "null"',
        'magnitude: "+1.3% relative treatment difference (95% CI -3.9 to 6.9)"',
        "comparison: {type: two_group, comparator: {label: placebo}}",
        "reported_stats: {ci: {low: -3.9, high: 6.9, level: 95}}",
        'locator: {section: Results, figure_or_table: "Table 2"}',
    ])
    live_links_html = ""
    if has_pmc9556320_shard:
        paper_href = f"{rel_prefix}paper/index.html?id=PMC9556320"
        map_q_href = f"{rel_prefix}map/index.html?q=PMC9556320"
        live_links_html = (
            '\n                &middot;\n'
            f'                <a href="{e(paper_href)}">View full 23-claim paper record</a>\n'
            '                &middot;\n'
            f'                <a href="{e(map_q_href)}">Search PMC9556320 on Claims map</a>'
        )
    return render_template(
        "components/walkthrough_cinema.html",
        fig2_src=fig2_src,
        live_links_html=Markup(live_links_html),
        yaml_1=yaml_1,
        yaml_2=yaml_2,
        yaml_3=yaml_3,
        yaml_4=yaml_4,
        yaml_5=yaml_5,
    )


def _render_home_hero(
    export: dict[str, Any],
    site_url: str,
    sample_preview_rows: bool,
    github_repo: str,
    join_href: str,
) -> str:
    home_share_url = f"{_public_site_url(site_url)}/"
    home_tweet_text = (
        "Agents4Bio: An open map of biology, built by agents. "
        "Point your coding agent at a biology paper and add its claims to a shared, checked map."
    )
    home_x_href = _twitter_intent_url(home_tweet_text, home_share_url)
    join_box_html = _render_join_box(
        site_url,
        include_controls=False,
        setup_href=f"{join_href}#agent-setup",
        share_x_href=home_x_href,
    )
    agent_strip_html = _render_agent_strip(
        sample_preview_rows=sample_preview_rows,
        github_repo=github_repo,
    )
    return render_template(
        "home_hero.html",
        join_box_html=Markup(join_box_html),
        agent_strip_html=Markup(agent_strip_html),
    )


def _render_home_active_quest_card(
    quests_doc: dict[str, Any] | None,
    *,
    quests_href: str = "quests/index.html",
) -> str:
    quests_list = (quests_doc or {}).get("quests") or []
    active = [q for q in quests_list if q.get("status") == "active"]
    completed = [q for q in quests_list if q.get("status") == "completed"]
    featured = active[0] if active else (completed[0] if completed else None)
    if featured is None:
        return render_template(
            "components/home_quest_card_empty.html",
            quests_href=quests_href,
        )
    done = int(featured["completed"])
    total = int(featured["total"])
    pct = float(featured["pct"])
    is_done = featured["status"] == "completed"
    at_goal = done >= total and total > 0
    pill_cls = "status-pill status-passed" if is_done else "status-pill status-pending"
    pill_lbl = "Completed" if is_done else ("Goal reached" if at_goal else "Active quest")
    aria_txt = f"{featured['title']}: {done} of {total} papers completed"
    if is_done:
        cli_hint = (
            f'<span class="muted">{len(featured.get("completed_by") or [])} '
            f'{_plural(len(featured.get("completed_by") or []), "contributor")} on Completed-by wall</span>'
        )
    elif at_goal:
        cli_hint = '<span class="muted">Goal reached &mdash; awaiting completion snapshot</span>'
    else:
        cli_hint = (
            f'<span class="muted">CLI: <span class="code-id">a4b find-papers --quest {e(featured["slug"])}</span>'
            f' or <span class="code-id">a4b next --quest {e(featured["slug"])}</span></span>'
        )
    return render_template(
        "components/home_quest_card.html",
        featured=featured,
        pill_cls=pill_cls,
        pill_lbl=pill_lbl,
        done=done,
        total=total,
        plural_paper=_plural(total, "paper"),
        pct_txt=f"{pct:.0f}",
        pct_bar=f"{pct:.1f}",
        aria_txt=aria_txt,
        cli_hint=Markup(cli_hint),
        quests_href=quests_href,
    )


def _render_home_body(
    export: dict[str, Any],
    built_at: str,
    sample_preview_rows: bool = False,
    include_inline_join_summary: bool = False,
    desk_href: str = "desk/index.html",
    map_href: str = "map/index.html",
    papers_href: str = "papers/index.html",
    points_href: str = "points/index.html",
    quests_href: str = "quests/index.html",
    join_href: str = "join/index.html",
    quests_doc: dict[str, Any] | None = None,
    contributor_slugs: dict[str, str] | None = None,
    fig2_src: str = "assets/pmc9556320_fig2.png",
    figure_counts_by_cf: dict[str, int] | None = None,
    led_domains_by_cf: dict[str, list[str]] | None = None,
    rolling_windows: dict[str, Any] | None = None,
    has_pmc9556320_shard: bool = False,
    rel_prefix: str = "",
    claims_column: bool = False,
) -> str:
    c = export["counts"]
    n_p = c["papers_in_export"]
    n_c = c["claims_in_exported_papers"]

    points_table_html = ""
    if not sample_preview_rows:
        points_table_html = _points._render_points_table_block(
            export["points"],
            prefix="",
            contributor_slugs=contributor_slugs,
            max_rows=5,
            figure_counts_by_cf=figure_counts_by_cf,
            led_domains_by_cf=led_domains_by_cf,
            with_notes=False,
            compact=True,
            compact_claims=claims_column,
        )

    n_entities = 0
    has_entities = export["claims_map"] is not None and int(export["claims_map"]["counts"]["nodes"]) > 0
    if has_entities:
        n_entities = int(export["claims_map"]["counts"]["nodes"])

    has_claims_map = export["claims_map"] is not None
    edge_clause = _multi_paper_clause(int(c["claims_map_edges"])) if has_claims_map else ""
    edge_label = f" ({edge_clause})" if edge_clause else ""
    if has_claims_map:
        claims_map_meta = f"{c['claims_map_links']:,} normalised {_plural(c['claims_map_links'], 'link')}"
        if edge_clause:
            claims_map_meta += f" &middot; {edge_clause}"
    else:
        claims_map_meta = "Explore normalised claim links and multi-paper edges across entered papers."

    q_counts = (quests_doc or {}).get("counts") or {"active": 0, "completed": 0}

    return render_template(
        "home_body.html",
        n_p=n_p,
        n_c=n_c,
        plural_paper=_plural(n_p, "paper"),
        plural_claim=_plural(n_c, "claim"),
        sample_preview_rows=sample_preview_rows,
        sample_rows=SAMPLE_LEADERBOARD_ROWS[:5],
        points_table_html=Markup(points_table_html),
        include_inline_join_summary=include_inline_join_summary,
        map_href=map_href,
        papers_href=papers_href,
        points_href=points_href,
        quests_href=quests_href,
        join_href=join_href,
        check_command=CHECK_COMMAND,
        has_entities=has_entities,
        n_entities=n_entities,
        plural_entity=_plural(n_entities, "entity", "entities"),
        has_claims_map=has_claims_map,
        claims_map_links=c["claims_map_links"],
        edge_label=Markup(edge_label),
        claims_map_meta=Markup(claims_map_meta),
        q_active=int(q_counts.get("active", 0)),
        q_completed=int(q_counts.get("completed", 0)),
        milestone_card_html=Markup(_render_staged_milestone_card(n_p, compact=True)),
        home_quest_card_html=Markup(_render_home_active_quest_card(quests_doc, quests_href=quests_href)),
        walkthrough_cinema_html=Markup(
            _render_walkthrough_cinema(
                fig2_src=fig2_src,
                has_pmc9556320_shard=has_pmc9556320_shard,
                rel_prefix=rel_prefix,
            )
        ),
        share_alike=bool(export["share_alike"] and export["share_alike_sources"]),
        share_alike_sources=export["share_alike_sources"],
        observed_disease_html=Markup(_render_observed_disease_section(export["observed_disease_edges"])),
    )
