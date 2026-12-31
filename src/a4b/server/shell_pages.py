"""Thin static shell builder and dynamic server-rendered HTML pages.

This module intentionally avoids importing ``fastapi`` or ``uvicorn`` at module load
so CLI builders and orchestration scripts can import it in lightweight environments.
"""

from __future__ import annotations

from datetime import datetime, timezone
import html
import json
from pathlib import Path
import re
import shutil
from typing import Any
from urllib.parse import quote as url_quote
from xml.sax.saxutils import escape as xml_escape

from a4b._formatting import PUBLIC_SITE_URL, public_site_url, safe_https_url
from a4b.server.fts import (
    PROGRESS_HANDLER_STEPS,
    QUERY_TIMEOUT_SECONDS,
    assert_no_quote_fields,
    open_ro_immutable,
    run_with_progress_timeout,
)
from a4b.server import paper_api

SITE_NAME = "Agents for Biology"
DEFAULT_SITE_URL = PUBLIC_SITE_URL
DEFAULT_GITHUB_REPO = "Harlan144/Agents4Bio"
KOFI_URL = "https://ko-fi.com/harlanstevens"
SITE_BUILD_MARKER = ".a4b_site_build"
META_DESCRIPTION = (
    "Open knowledge map of biology claims, experimental context, and processed data."
)

PAPER_ID_RE = re.compile(r"^(?:PMC|PMID)[0-9]{1,12}$")
PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$")
PMID_RE = re.compile(r"^PMID([0-9]{1,12})$")
HANDLE_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
DISEASE_CURIE_RE = re.compile(r"^([A-Za-z]+):([A-Za-z0-9]+)$")

REQUIRED_MAP_TABLES: frozenset[str] = frozenset({"meta", "papers", "nodes", "links", "claims"})
FONT_SPECS: tuple[tuple[str, str, str], ...] = (
    ("Newsreader", "Newsreader-latin.woff2", "200 800"),
    ("Inter", "Inter-latin.woff2", "100 900"),
    ("JetBrains Mono", "JetBrainsMono-latin.woff2", "100 800"),
)
SHELL_PAGE_PATHS: tuple[str, ...] = (
    "index.html",
    "papers/index.html",
    "paper/index.html",
    "disease/index.html",
    "map/index.html",
    "join/index.html",
    "about/index.html",
    "walkthrough/index.html",
    "points/index.html",
    "quests/index.html",
    "live/index.html",
    "desk/index.html",
)
_RECENT_PAPERS_LIMIT = 25
_TOP_CONTRIBUTORS_LIMIT = 50
_DISEASES_LIST_LIMIT = 100
_IN_BATCH_SIZE = 500


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _xml_e(value: str) -> str:
    return xml_escape(value, {'"': "&quot;", "'": "&apos;"})


def _github_repo_slug(github_repo: str) -> str:
    clean = (github_repo or "").strip()
    return clean if GITHUB_REPO_RE.fullmatch(clean) else DEFAULT_GITHUB_REPO


def _format_date_only(stamp: str) -> str:
    txt = (stamp or "").strip()
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", txt)
    if match:
        try:
            return datetime.strptime(match.group(1), "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            pass
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _format_iso_utc(stamp: str) -> str:
    txt = (stamp or "").strip()
    if txt:
        for fmt in ("%Y-%m-%d %H:%M UTC", "%Y-%m-%d %H:%M:%S UTC"):
            try:
                return datetime.strptime(txt, fmt).replace(tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                pass
        try:
            iso_txt = txt[:-1] + "+00:00" if txt.endswith("Z") else txt
            return datetime.fromisoformat(iso_txt).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            pass
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _assert_regular_no_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing symlink for {label}: {path}")
    if not path.is_file():
        raise FileNotFoundError(f"required {label} not found: {path}")


def _assert_dir_no_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing symlink directory for {label}: {path}")
    if not path.is_dir():
        raise FileNotFoundError(f"required {label} directory not found: {path}")


def _copy_tree_no_symlinks(src: Path, dst: Path) -> None:
    _assert_dir_no_symlink(src, "assets source")
    resolved_src = src.resolve(strict=True)
    dst.mkdir(parents=True, exist_ok=True)
    for item in sorted(src.iterdir()):
        if item.is_symlink():
            raise ValueError(f"refusing symlink inside assets directory: {item}")
        resolved_item = item.resolve(strict=True)
        if not resolved_item.is_relative_to(resolved_src):
            raise ValueError(f"asset entry escapes assets directory: {item}")
        target = dst / item.name
        if item.is_dir():
            _copy_tree_no_symlinks(item, target)
        elif item.is_file():
            shutil.copy2(item, target)
        else:
            raise ValueError(f"refusing non-regular asset entry: {item}")


def _build_font_face_css(fonts_dir: Path) -> str:
    if not fonts_dir.exists():
        return ""
    _assert_dir_no_symlink(fonts_dir, "fonts")
    blocks: list[str] = []
    for family, filename, weight_range in FONT_SPECS:
        fpath = fonts_dir / filename
        if not fpath.exists():
            continue
        _assert_regular_no_symlink(fpath, f"font {filename}")
        raw = fpath.read_bytes()
        if raw[:4] != b"wOF2":
            raise ValueError(f"{fpath.name} is not a valid WOFF2 font")
        blocks.append(
            f'@font-face {{\n'
            f'  font-family: "{family}";\n'
            f'  font-style: normal;\n'
            f'  font-weight: {weight_range};\n'
            f'  font-display: swap;\n'
            f'  src: url("fonts/{filename}") format("woff2");\n'
            f'}}'
        )
    return ("\n".join(blocks) + "\n") if blocks else ""


def _render_shell_html(
    *,
    title: str,
    active_nav: str,
    prefix: str,
    hero_html: str,
    body_html: str,
    built_at: str,
    site_url: str,
    github_repo: str,
    page_rel_path: str = "",
    description: str = META_DESCRIPTION,
    extra_scripts: tuple[str, ...] = (),
    extra_feed_links: tuple[tuple[str, str], ...] = (),
) -> str:
    public_base = public_site_url(site_url)
    repo_slug = _github_repo_slug(github_repo)
    repo_url = f"https://github.com/{repo_slug}"
    built_iso = _format_iso_utc(built_at)
    built_date = _format_date_only(built_at)
    clean_rel = page_rel_path.lstrip("/")
    canonical_url = f"{public_base}/{clean_rel}" if clean_rel else f"{public_base}/"

    if prefix == "/":
        home_href = "/"
        papers_href = "/papers/"
        desk_href = "/desk/"
        map_href = "/map/"
        quests_href = "/quests/"
        wt_href = "/walkthrough/"
        points_href = "/points/"
        live_href = "/live/"
        about_href = "/about/"
        join_href = "/join/"
        join_txt_href = "/join.txt"
        all_feed_href = "/feeds/all.xml"
        assets_base = "/assets/"
    else:
        home_href = f"{prefix}index.html"
        papers_href = f"{prefix}papers/index.html"
        desk_href = f"{prefix}desk/index.html"
        map_href = f"{prefix}map/index.html"
        quests_href = f"{prefix}quests/index.html"
        wt_href = f"{prefix}walkthrough/index.html"
        points_href = f"{prefix}points/index.html"
        live_href = f"{prefix}live/index.html"
        about_href = f"{prefix}about/index.html"
        join_href = f"{prefix}join/index.html"
        join_txt_href = f"{prefix}join.txt"
        all_feed_href = f"{prefix}feeds/all.xml"
        assets_base = f"{prefix}assets/"

    map_download_href = f"https://github.com/{repo_slug}/releases/download/map-latest/a4b_map.sqlite.gz"

    def _cls(key: str) -> str:
        return ' class="is-active"' if key == active_nav else ""

    def _drop_cls(keys: tuple[str, ...]) -> str:
        return "nav-drop-summary is-active" if active_nav in keys else "nav-drop-summary"

    feed_links_html = "\n  ".join(
        f'<link rel="alternate" type="application/atom+xml" title="{_e(ftitle)}" href="{_e(fhref)}" />'
        for ftitle, fhref in ((f"{SITE_NAME} - All Updates", all_feed_href), *extra_feed_links)
    )
    extra_scripts_html = "".join(
        f'\n  <script src="{_e(assets_base)}{_e(script)}"></script>'
        for script in extra_scripts
        if script != "app.js"
    )
    live_cls = "nav-live-link is-active" if active_nav == "live" else "nav-live-link"
    join_cta_cls = "nav-cta nav-cta-join is-active" if active_nav == "join" else "nav-cta nav-cta-join"

    return (
        '<!DOCTYPE html>\n'
        '<html lang="en" id="top">\n'
        '<head>\n'
        '  <meta charset="UTF-8" />\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1.0" />\n'
        f'  <meta name="description" content="{_e(description)}" />\n'
        f'  <meta name="a4b-built-at" content="{_e(built_iso)}" />\n'
        f'  <link rel="canonical" href="{_e(canonical_url)}" />\n'
        f'  {feed_links_html}\n'
        f'  <title>{_e(title)} | {_e(SITE_NAME)}</title>\n'
        '  <script>(function(){try{var t=localStorage.getItem("a4b-theme");'
        'if(t==="light"||t==="dark"){document.documentElement.dataset.theme=t;}}catch(e){}})();</script>\n'
        f'  <link rel="icon" type="image/svg+xml" href="{_e(assets_base)}favicon.svg" />\n'
        f'  <link rel="stylesheet" href="{_e(assets_base)}tokens.css" />\n'
        f'  <link rel="stylesheet" href="{_e(assets_base)}site.css" />\n'
        '</head>\n'
        '<body>\n'
        '  <header class="site-header">\n'
        '    <div class="container header-inner">\n'
        f'      <a class="brand" href="{_e(home_href)}">\n'
        f'        <img class="brand-icon" src="{_e(assets_base)}favicon.svg" width="28" height="28" alt="" aria-hidden="true" />\n'
        f'        <span class="brand-wordmark">{_e(SITE_NAME)}</span>\n'
        '      </a>\n'
        f'      <a class="nav-join-compact" href="{_e(join_href)}">Join</a>\n'
        '      <button type="button" class="nav-menu-toggle" data-nav-menu-toggle aria-expanded="false" aria-controls="primary-nav" aria-label="Menu">'
        '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true">'
        '<path d="M2 4h12M2 8h12M2 12h12"/></svg><span class="nav-menu-label">Menu</span></button>\n'
        '      <nav class="nav-bar" id="primary-nav" aria-label="Primary">\n'
        '        <details class="nav-drop" name="nav-menu">\n'
        f'          <summary class="{_e(_drop_cls(("map", "papers", "desk", "quests")))}">Map</summary>\n'
        '          <div class="nav-drop-menu">\n'
        f'            <a href="{_e(map_href)}"{_cls("map")}><span class="nav-drop-title">Claims map</span>'
        '<span class="nav-drop-sub">Interactive claim network &amp; links</span></a>\n'
        f'            <a href="{_e(papers_href)}"{_cls("papers")}><span class="nav-drop-title">Papers</span>'
        '<span class="nav-drop-sub">All entered open-access papers</span></a>\n'
        f'            <a href="{_e(desk_href)}"{_cls("desk")}><span class="nav-drop-title">Diseases</span>'
        '<span class="nav-drop-sub">Observed &amp; open-core gene coverage by disease</span></a>\n'
        f'            <a href="{_e(quests_href)}"{_cls("quests")}><span class="nav-drop-title">Missions &amp; Quests</span>'
        '<span class="nav-drop-sub">Finite paper goals &amp; progress</span></a>\n'
        f'            <a href="{_e(map_download_href)}" target="_blank" rel="noopener noreferrer">'
        '<span class="nav-drop-title">Download full map</span>'
        '<span class="nav-drop-sub">One-file SQLite snapshot (CC BY 4.0)</span></a>\n'
        '          </div>\n'
        '        </details>\n'
        f'        <a class="{_e(live_cls)}" href="{_e(live_href)}">'
        '<span class="nav-live-dot" aria-hidden="true"></span><span>Live</span></a>\n'
        '        <details class="nav-drop" name="nav-menu">\n'
        f'          <summary class="{_e(_drop_cls(("points", "contributors")))}">People</summary>\n'
        '          <div class="nav-drop-menu">\n'
        f'            <a href="{_e(points_href)}"{_cls("points")}><span class="nav-drop-title">Leaderboard</span>'
        '<span class="nav-drop-sub">Contributor rankings &amp; profiles</span></a>\n'
        '          </div>\n'
        '        </details>\n'
        '        <details class="nav-drop" name="nav-menu">\n'
        f'          <summary class="{_e(_drop_cls(("walkthrough", "about")))}">About</summary>\n'
        '          <div class="nav-drop-menu">\n'
        f'            <a href="{_e(wt_href)}"{_cls("walkthrough")}><span class="nav-drop-title">Walkthrough</span>'
        '<span class="nav-drop-sub">Step-by-step example record</span></a>\n'
        f'            <a href="{_e(about_href)}"{_cls("about")}><span class="nav-drop-title">About &amp; rules</span>'
        '<span class="nav-drop-sub">Mission, CC BY 4.0 data, and verification</span></a>\n'
        '          </div>\n'
        '        </details>\n'
        f'        <a class="nav-github-link" href="{_e(repo_url)}" target="_blank" rel="noopener noreferrer" aria-label="GitHub repository"><span>GitHub</span></a>\n'
        f'        <a class="{_e(join_cta_cls)}" href="{_e(join_href)}">Join</a>\n'
        '      </nav>\n'
        '    </div>\n'
        '  </header>\n'
        '  <main class="container">\n'
        f'    {hero_html}\n'
        f'    {body_html}\n'
        '  </main>\n'
        '  <footer class="site-footer">\n'
        '    <div class="container footer-row">\n'
        f'      <span>{_e(SITE_NAME)} &middot; Open-core data under CC BY 4.0 &middot; Code under MIT</span>\n'
        f'      <span>Last built {_e(built_date)} &middot; Early research record &mdash; not peer-reviewed or medical advice &middot; '
        f'<a href="{_e(repo_url)}" target="_blank" rel="noopener noreferrer">GitHub</a> &middot; '
        f'<a href="{_e(join_txt_href)}">join.txt</a> &middot; '
        f'<a href="{_e(all_feed_href)}">Atom feed</a> &middot; '
        f'<a href="{_e(KOFI_URL)}" rel="noopener noreferrer">Support on Ko-fi</a></span>\n'
        '      <button type="button" class="footer-theme-toggle" data-theme-toggle aria-label="Switch color theme" aria-pressed="false">'
        '<span data-theme-toggle-label>Dark</span></button>\n'
        '    </div>\n'
        '  </footer>\n'
        f'  <script src="{_e(assets_base)}app.js"></script>{extra_scripts_html}\n'
        '</body>\n'
        '</html>\n'
    )


def _render_not_found_html(
    *,
    heading: str,
    message: str,
    site_url: str,
    github_repo: str,
    back_href: str,
    back_label: str,
) -> str:
    hero_html = (
        '<section class="hero-opening" style="padding-bottom:var(--s-3);">\n'
        f'  <p class="eyebrow"><a href="{_e(back_href)}">&larr; {_e(back_label)}</a></p>\n'
        f'  <h1>{_e(heading)}</h1>\n'
        f'  <p class="hero-sub">{_e(message)}</p>\n'
        '</section>'
    )
    body_html = (
        '<section class="page-section" style="border-top:none;padding-top:var(--s-2);">\n'
        '  <div class="progress-surface">\n'
        f'    <p>{_e(message)}</p>\n'
        f'    <p><a class="btn-secondary-sm" href="{_e(back_href)}">{_e(back_label)}</a></p>\n'
        '  </div>\n'
        '</section>'
    )
    return _render_shell_html(
        title=heading,
        active_nav="papers",
        prefix="/",
        hero_html=hero_html,
        body_html=body_html,
        built_at="",
        site_url=site_url,
        github_repo=github_repo,
    )


def _table_exists(conn: Any, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (name,),
    ).fetchone()
    return row is not None


def _load_map_summary(map_db_path: Path) -> dict[str, Any]:
    _assert_regular_no_symlink(map_db_path, "map SQLite database")
    conn = open_ro_immutable(map_db_path)
    try:
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if r[0]
        }
        missing = REQUIRED_MAP_TABLES - tables
        if missing:
            raise ValueError(f"map database missing required tables: {', '.join(sorted(missing))}")
        meta_rows = conn.execute("SELECT * FROM meta").fetchall()
        if len(meta_rows) != 1:
            raise ValueError(f"expected 1 row in meta table, got {len(meta_rows)}")
        meta = meta_rows[0]
        meta_keys = set(meta.keys())

        counts = {
            "papers": int(meta["paper_count"]),
            "claims": int(meta["claim_count"]),
            "nodes": int(meta["node_count"]),
            "links": int(meta["link_count"]),
            "edges": int(meta["edge_count"]) if "edge_count" in meta_keys else 0,
            "single_claim_links": (
                int(meta["single_claim_link_count"]) if "single_claim_link_count" in meta_keys else 0
            ),
            "method_performance_claims": (
                int(meta["method_performance_claim_count"])
                if "method_performance_claim_count" in meta_keys
                else 0
            ),
            "open_targets_rows": (
                int(meta["open_targets_row_count"]) if "open_targets_row_count" in meta_keys else 0
            ),
            "l2_multi_paper_bundles": 0,
        }
        if "link_bundles" in tables:
            l2_row = conn.execute(
                "SELECT COUNT(*) FROM link_bundles WHERE layer = 'L2' AND paper_count >= 2"
            ).fetchone()
            counts["l2_multi_paper_bundles"] = int(l2_row[0]) if l2_row is not None else 0

        recent_rows = conn.execute(
            "SELECT paper_id, title, journal, year, contributor_handle, claim_count, added_at, retracted "
            "FROM papers "
            "WHERE added_at IS NOT NULL "
            "ORDER BY added_at DESC, paper_id ASC "
            "LIMIT ?",
            (_RECENT_PAPERS_LIMIT,),
        ).fetchall()
        if len(recent_rows) < _RECENT_PAPERS_LIMIT:
            recent_rows.extend(
                conn.execute(
                    "SELECT paper_id, title, journal, year, contributor_handle, claim_count, added_at, retracted "
                    "FROM papers "
                    "WHERE added_at IS NULL "
                    "ORDER BY paper_id ASC "
                    "LIMIT ?",
                    (_RECENT_PAPERS_LIMIT - len(recent_rows),),
                ).fetchall()
            )
        recent_papers = [
            {
                "paper_id": str(r["paper_id"]),
                "title": str(r["title"]),
                "journal": str(r["journal"]) if r["journal"] is not None else "",
                "year": int(r["year"]) if r["year"] is not None else None,
                "contributor_handle": (
                    str(r["contributor_handle"]) if r["contributor_handle"] is not None else ""
                ),
                "claim_count": int(r["claim_count"]),
                "added_at": str(r["added_at"]) if r["added_at"] is not None else "",
                "retracted": bool(r["retracted"]),
            }
            for r in recent_rows
        ]

        disease_rows = conn.execute(
            "SELECT registry_id AS disease_id, MIN(label) AS name, "
            "COALESCE(SUM(claim_count), 0) AS claim_count, "
            "COALESCE(MAX(paper_count), 0) AS paper_count "
            "FROM nodes "
            "WHERE kind = 'disease' AND registry_id IS NOT NULL AND TRIM(registry_id) != '' "
            "GROUP BY registry_id "
            "ORDER BY claim_count DESC, paper_count DESC, LOWER(MIN(label)) ASC, registry_id ASC "
            "LIMIT ?",
            (_DISEASES_LIST_LIMIT,),
        ).fetchall()
        diseases = [
            {
                "disease_id": str(r["disease_id"]),
                "name": str(r["name"]),
                "claim_count": int(r["claim_count"]),
                "paper_count": int(r["paper_count"]),
                "open_targets_row_count": 0,
            }
            for r in disease_rows
        ]

        if diseases and "open_targets_derived" in tables:
            ot_by_id: dict[str, int] = {}
            d_ids = [d["disease_id"] for d in diseases]
            for i in range(0, len(d_ids), _IN_BATCH_SIZE):
                chunk = d_ids[i : i + _IN_BATCH_SIZE]
                ph = ",".join("?" for _ in chunk)
                ot_rows = conn.execute(
                    f"SELECT disease_id, COUNT(*) AS cnt FROM open_targets_derived "
                    f"WHERE licence_layer = 'open_core' AND disease_id IN ({ph}) "
                    "GROUP BY disease_id",
                    chunk,
                ).fetchall()
                for otr in ot_rows:
                    ot_by_id[str(otr["disease_id"])] = int(otr["cnt"])
            for d in diseases:
                d["open_targets_row_count"] = ot_by_id.get(d["disease_id"], 0)
        elif not diseases and "open_targets_derived" in tables:
            ot_rows = conn.execute(
                "SELECT disease_id, MIN(disease_name) AS name, COUNT(*) AS cnt "
                "FROM open_targets_derived "
                "WHERE licence_layer = 'open_core' "
                "GROUP BY disease_id "
                "ORDER BY cnt DESC, disease_id ASC "
                "LIMIT ?",
                (_DISEASES_LIST_LIMIT,),
            ).fetchall()
            diseases = [
                {
                    "disease_id": str(r["disease_id"]),
                    "name": str(r["name"]),
                    "claim_count": 0,
                    "paper_count": 0,
                    "open_targets_row_count": int(r["cnt"]),
                }
                for r in ot_rows
            ]

        if "_contributor_stats" in tables:
            contrib_rows = conn.execute(
                "SELECT contributor_handle, paper_count, claim_count "
                "FROM _contributor_stats "
                "ORDER BY paper_count DESC, claim_count DESC, contributor_handle ASC "
                "LIMIT ?",
                (_TOP_CONTRIBUTORS_LIMIT,),
            ).fetchall()
            distinct_row = conn.execute("SELECT COUNT(*) FROM _contributor_stats").fetchone()
        else:
            contrib_rows = conn.execute(
                "SELECT contributor_handle, COUNT(*) AS paper_count, "
                "COALESCE(SUM(claim_count), 0) AS claim_count "
                "FROM papers "
                "WHERE contributor_handle IS NOT NULL AND TRIM(contributor_handle) != '' "
                "GROUP BY contributor_handle "
                "ORDER BY paper_count DESC, claim_count DESC, contributor_handle ASC "
                "LIMIT ?",
                (_TOP_CONTRIBUTORS_LIMIT,),
            ).fetchall()
            distinct_row = conn.execute(
                "SELECT COUNT(DISTINCT contributor_handle) FROM papers "
                "WHERE contributor_handle IS NOT NULL AND TRIM(contributor_handle) != ''"
            ).fetchone()
        top_contributors = [
            {
                "contributor_handle": str(r["contributor_handle"]),
                "paper_count": int(r["paper_count"]),
                "claim_count": int(r["claim_count"]),
            }
            for r in contrib_rows
        ]
        counts["contributors"] = int(distinct_row[0]) if distinct_row is not None else 0

        summary = {
            "built_at": str(meta["built_at"]),
            "build_commit": str(meta["build_commit"]),
            "license": str(meta["license"]) if "license" in meta_keys else "CC BY 4.0",
            "counts": counts,
            "recent_papers": recent_papers,
            "diseases": diseases,
            "top_contributors": top_contributors,
        }
        assert_no_quote_fields(summary)
        return summary
    finally:
        conn.close()


def _load_reviews_summary(reviews_db_path: Path) -> dict[str, int]:
    _assert_regular_no_symlink(reviews_db_path, "reviews SQLite database")
    conn = open_ro_immutable(reviews_db_path)
    try:
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if r[0]
        }
        known = {"paper_reviews", "review_filings", "reviewer_tally", "paper_verifications"}
        if not (tables & known):
            raise ValueError(f"reviews database missing expected tables: {', '.join(sorted(known))}")
        out = {
            "review_rows": 0,
            "papers_reviewed": 0,
            "review_filings": 0,
            "reviewers": 0,
            "verified_claims": 0,
        }
        if "paper_reviews" in tables:
            row = conn.execute(
                "SELECT COUNT(*), COUNT(DISTINCT paper_id) FROM paper_reviews"
            ).fetchone()
            out["review_rows"] = int(row[0])
            out["papers_reviewed"] = int(row[1])
        if "review_filings" in tables:
            row = conn.execute("SELECT COUNT(*) FROM review_filings WHERE earns = 1").fetchone()
            out["review_filings"] = int(row[0])
        if "reviewer_tally" in tables:
            row = conn.execute("SELECT COUNT(*) FROM reviewer_tally").fetchone()
            out["reviewers"] = int(row[0])
        if "paper_verifications" in tables:
            row = conn.execute(
                "SELECT COUNT(*) FROM paper_verifications "
                "WHERE effective_status IN ('machine_verified', 'reader_verified')"
            ).fetchone()
            out["verified_claims"] = int(row[0])
        return out
    finally:
        conn.close()


def _render_recent_papers_table(recent_papers: list[dict[str, Any]], *, prefix: str) -> str:
    if not recent_papers:
        return '<div class="progress-surface">No papers recorded in this snapshot.</div>'
    rows_html: list[str] = []
    for p in recent_papers:
        pid = p["paper_id"]
        pid_q = url_quote(pid, safe="")
        title_link = f'<a href="{_e(prefix)}paper/index.html?id={_e(pid_q)}">{_e(p["title"])}</a>'
        retract_pill = ' <span class="status-pill status-refused">Retracted</span>' if p["retracted"] else ""
        meta_bits = [b for b in (p["journal"], str(p["year"]) if p["year"] is not None else "") if b]
        meta_txt = " &middot; ".join(_e(b) for b in meta_bits)
        handle = p["contributor_handle"]
        if handle and HANDLE_RE.fullmatch(handle):
            contrib_cell = f'<a class="code-id" href="/contributors/{_e(url_quote(handle, safe=""))}/">{_e(handle)}</a>'
        elif handle:
            contrib_cell = f'<span class="code-id">{_e(handle)}</span>'
        else:
            contrib_cell = '<span class="muted">&mdash;</span>'
        rows_html.append(
            "<tr>"
            f'<td><a class="code-id" href="/papers/{_e(pid_q)}/">{_e(pid)}</a></td>'
            f'<td>{title_link}{retract_pill}'
            + (f'<div class="muted" style="font-size:var(--text-sm);">{meta_txt}</div>' if meta_txt else "")
            + "</td>"
            f'<td>{p["claim_count"]:,}</td>'
            f"<td>{contrib_cell}</td>"
            "</tr>"
        )
    return (
        '<div class="table-surface">\n'
        '<table class="clean-table">\n'
        "<thead><tr><th>ID</th><th>Title</th><th>Claims</th><th>Contributor</th></tr></thead>\n"
        f'<tbody>{"".join(rows_html)}</tbody>\n'
        "</table>\n"
        "</div>"
    )


def _render_diseases_table(diseases: list[dict[str, Any]]) -> str:
    if not diseases:
        return '<div class="progress-surface">No disease records available in this snapshot.</div>'
    rows_html: list[str] = []
    for d in diseases:
        did = d["disease_id"]
        did_underscore = did.replace(":", "_", 1)
        curie_q = url_quote(did, safe=":")
        view_href = f"/disease/?id={url_quote(did_underscore, safe='')}" if DISEASE_CURIE_RE.fullmatch(did) else "/disease/"
        rows_html.append(
            "<tr>"
            f'<td><a class="code-id" href="{_e(view_href)}">{_e(did)}</a></td>'
            f'<td>{_e(d["name"])}</td>'
            f'<td>{d["claim_count"]:,}</td>'
            f'<td>{d["paper_count"]:,}</td>'
            f'<td>{d["open_targets_row_count"]:,}</td>'
            f'<td><a href="/api/v1/diseases/{_e(curie_q)}">JSON</a></td>'
            "</tr>"
        )
    return (
        '<div class="table-surface">\n'
        '<table class="clean-table">\n'
        "<thead><tr><th>Disease ID</th><th>Name</th><th>Claims</th><th>Papers</th><th>Open Targets rows</th><th>API</th></tr></thead>\n"
        f'<tbody>{"".join(rows_html)}</tbody>\n'
        "</table>\n"
        "</div>"
    )


def _render_contributors_table(top_contributors: list[dict[str, Any]]) -> str:
    if not top_contributors:
        return '<div class="progress-surface">No contributor records available in this snapshot.</div>'
    rows_html: list[str] = []
    for idx, c in enumerate(top_contributors, start=1):
        handle = c["contributor_handle"]
        if HANDLE_RE.fullmatch(handle):
            handle_cell = f'<a class="code-id" href="/contributors/{_e(url_quote(handle, safe=""))}/">{_e(handle)}</a>'
        else:
            handle_cell = f'<span class="code-id">{_e(handle)}</span>'
        rows_html.append(
            "<tr>"
            f"<td>{idx}</td>"
            f"<td>{handle_cell}</td>"
            f'<td>{c["paper_count"]:,}</td>'
            f'<td>{c["claim_count"]:,}</td>'
            "</tr>"
        )
    return (
        '<div class="table-surface">\n'
        '<table class="clean-table">\n'
        "<thead><tr><th>Rank</th><th>Contributor</th><th>Papers</th><th>Claims</th></tr></thead>\n"
        f'<tbody>{"".join(rows_html)}</tbody>\n'
        "</table>\n"
        "</div>"
    )


def _render_stat_grid(counts: dict[str, int], review_counts: dict[str, int] | None = None) -> str:
    items: list[tuple[str, str]] = [
        ("Papers", f'{counts["papers"]:,}'),
        ("Claims", f'{counts["claims"]:,}'),
        ("Nodes", f'{counts["nodes"]:,}'),
        ("Links", f'{counts["links"]:,}'),
        ("Multi-paper edges", f'{counts["edges"]:,}'),
        ("Contributors", f'{counts["contributors"]:,}'),
    ]
    if review_counts is not None:
        items.append(("Reviewed papers", f'{review_counts["papers_reviewed"]:,}'))
        items.append(("Review rows", f'{review_counts["review_rows"]:,}'))
    cards = "".join(
        f'<div class="metric-item"><div class="metric-value">{_e(val)}</div><div class="metric-label">{_e(lbl)}</div></div>'
        for lbl, val in items
    )
    return f'<div class="metrics-row">{cards}</div>'


def _render_sitemap_xml(page_rels: list[str], *, site_url: str, lastmod: str) -> str:
    public_base = public_site_url(site_url)
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for rel in page_rels:
        clean = rel.lstrip("/")
        if clean == "index.html":
            loc = f"{public_base}/"
        elif clean.endswith("/index.html"):
            loc = f"{public_base}/{clean[:-len('index.html')]}"
        else:
            loc = f"{public_base}/{clean}"
        lines.append(f"  <url><loc>{_xml_e(loc)}</loc><lastmod>{_xml_e(lastmod)}</lastmod></url>")
    lines.append("</urlset>\n")
    return "\n".join(lines)


def _write_shell_page(out_site_dir: Path, resolved_out: Path, rel: str, content: str) -> None:
    dest = (out_site_dir / rel).resolve()
    if not dest.is_relative_to(resolved_out) or dest == resolved_out:
        raise ValueError(f"refusing to write output path outside site root: {rel!r}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content, encoding="utf-8")


def build_thin_shell_site(
    repo_root: Path,
    map_db_path: Path,
    out_site_dir: Path,
    *,
    reviews_db_path: Path | None = None,
    site_url: str = DEFAULT_SITE_URL,
    github_repo: str = DEFAULT_GITHUB_REPO,
) -> dict[str, Any]:
    """Build a lightweight static shell site backed by live read-only SQLite API routes.

    Produces only the 12 shell HTML pages, ``assets/``, ``join.txt``, ``robots.txt``,
    and ``sitemap.xml``. Emits zero ``papers/shards/``, zero per-paper HTML files, and
    zero per-contributor HTML files.
    """
    root = Path(repo_root)
    db_path = Path(map_db_path)
    out_dir = Path(out_site_dir)

    _assert_dir_no_symlink(root, "repo_root")
    assets_src = root / "web" / "assets"
    _assert_dir_no_symlink(assets_src, "web/assets")
    join_md_path = root / "docs" / "JOIN.md"
    _assert_regular_no_symlink(join_md_path, "docs/JOIN.md")

    summary = _load_map_summary(db_path)
    review_counts = _load_reviews_summary(Path(reviews_db_path)) if reviews_db_path is not None else None
    counts = summary["counts"]
    built_at = summary["built_at"]
    public_base = public_site_url(site_url)
    repo_slug = _github_repo_slug(github_repo)

    if out_dir.is_symlink():
        raise ValueError(f"refusing symlink out_site_dir: {out_dir}")
    if out_dir.exists():
        if not out_dir.is_dir():
            raise ValueError(f"refusing to overwrite non-directory: {out_dir}")
        if any(out_dir.iterdir()) and not (out_dir / SITE_BUILD_MARKER).is_file():
            raise ValueError(
                f"refusing to overwrite non-empty directory {out_dir} lacking {SITE_BUILD_MARKER}"
            )
        shutil.rmtree(out_dir)

    out_dir.mkdir(parents=True, exist_ok=True)
    resolved_out = out_dir.resolve(strict=True)

    _copy_tree_no_symlinks(assets_src, out_dir / "assets")
    font_css = _build_font_face_css(assets_src / "fonts")
    tokens_src = assets_src / "tokens.css"
    if tokens_src.exists():
        _assert_regular_no_symlink(tokens_src, "web/assets/tokens.css")
        tokens_text = tokens_src.read_text(encoding="utf-8")
        (out_dir / "assets" / "tokens.css").write_text(font_css + tokens_text, encoding="utf-8")

    join_txt = join_md_path.read_text(encoding="utf-8")
    robots_txt = f"User-agent: *\nAllow: /\n\nSitemap: {public_base}/sitemap.xml\n"
    stats_html = _render_stat_grid(counts, review_counts)
    recent_table_root = _render_recent_papers_table(summary["recent_papers"], prefix="")
    recent_table_sub = _render_recent_papers_table(summary["recent_papers"], prefix="../")
    diseases_table = _render_diseases_table(summary["diseases"])
    contributors_table = _render_contributors_table(summary["top_contributors"])
    join_cmd = f"Read {public_base}/join.txt and follow it."

    pages: dict[str, str] = {
        "index.html": _render_shell_html(
            title="Home",
            active_nav="home",
            prefix="",
            hero_html=(
                '<section class="hero-opening">\n'
                f'  <p class="eyebrow">Open knowledge map &middot; {_e(summary["license"])}</p>\n'
                f'  <h1>{_e(SITE_NAME)}</h1>\n'
                '  <p class="hero-sub">Structured claims, experimental context, and open-core biological links served live from SQLite.</p>\n'
                '  <div class="paper-viewer-actions">\n'
                '    <a class="btn-primary" href="map/index.html">Explore Claims map</a>\n'
                '    <a class="btn-secondary-sm" href="papers/index.html">Browse papers</a>\n'
                '    <a class="btn-secondary-sm" href="join/index.html">Contribute</a>\n'
                '  </div>\n'
                '</section>'
            ),
            body_html=(
                f'<section class="page-section">{stats_html}</section>\n'
                '<section class="page-section">\n'
                '  <h2>Recent papers</h2>\n'
                f'  {recent_table_root}\n'
                '  <p><a href="papers/index.html">View all papers via live search &rarr;</a></p>\n'
                '</section>\n'
                '<section class="page-section">\n'
                '  <h2>Quick start</h2>\n'
                f'  <pre class="cli-pre"><code>{_e(join_cmd)}</code></pre>\n'
                '  <p><a href="join.txt">Read join.txt</a></p>\n'
                '</section>'
            ),
            built_at=built_at,
            site_url=site_url,
            github_repo=repo_slug,
            page_rel_path="",
        ),
        "papers/index.html": _render_shell_html(
            title="Papers",
            active_nav="papers",
            prefix="../",
            hero_html=(
                '<section class="hero-opening" style="padding-bottom:var(--s-3);">\n'
                '  <h1>Papers</h1>\n'
                f'  <p class="hero-sub">{counts["papers"]:,} papers indexed &middot; showing the {len(summary["recent_papers"])} most recently added.</p>\n'
                '</section>'
            ),
            body_html=(
                '<section class="page-section" style="border-top:none;padding-top:var(--s-2);">\n'
                '  <form class="search-toolbar" method="get" action="/api/papers">\n'
                '    <input class="search-field" type="search" name="q" placeholder="Query /api/papers by title, PMCID, journal, or DOI..." aria-label="Search papers" />\n'
                '    <button type="submit" class="btn-primary">Search API</button>\n'
                '  </form>\n'
                f'  {recent_table_sub}\n'
                '  <p class="muted">Full paginated index: <a href="/api/papers?limit=50&amp;offset=0">/api/papers</a></p>\n'
                '</section>'
            ),
            built_at=built_at,
            site_url=site_url,
            github_repo=repo_slug,
            page_rel_path="papers/",
        ),
        "paper/index.html": _render_shell_html(
            title="Paper details",
            active_nav="papers",
            prefix="../",
            hero_html=(
                '<section class="hero-opening" style="padding-bottom:var(--s-3);">\n'
                '  <p class="eyebrow"><a href="../papers/index.html">&larr; All papers</a></p>\n'
                '  <h1>Paper details</h1>\n'
                '  <p class="hero-sub">Inspect extracted claims, experimental context, and provenance for one paper.</p>\n'
                '</section>'
            ),
            body_html=(
                '<section class="page-section" style="border-top:none;padding-top:var(--s-2);">\n'
                f'  <div class="paper-viewer" data-paper-viewer data-shards-base="../papers/shards/" '
                f'data-api-base="/api/paper" data-map-href="../map/index.html" '
                f'data-papers-href="../papers/index.html" data-site-url="{_e(public_base)}">\n'
                '    <div class="progress-surface" data-paper-viewer-loading>Loading paper record&hellip;</div>\n'
                '    <noscript><div class="progress-surface">JavaScript is required for interactive loading. '
                '<a href="../papers/index.html">Browse papers &rarr;</a></div></noscript>\n'
                '  </div>\n'
                '</section>'
            ),
            built_at=built_at,
            site_url=site_url,
            github_repo=repo_slug,
            page_rel_path="paper/",
            extra_scripts=("paper_viewer.js",),
        ),
        "disease/index.html": _render_shell_html(
            title="Disease view",
            active_nav="desk",
            prefix="../",
            hero_html=(
                '<section class="hero-opening" style="padding-bottom:var(--s-3);">\n'
                '  <p class="eyebrow"><a href="../desk/index.html">&larr; All diseases</a></p>\n'
                '  <h1>Disease view</h1>\n'
                '  <p class="hero-sub">Open-core Open Targets genes, drugs, and baseline expression paired with claims from the map.</p>\n'
                '</section>'
            ),
            body_html=(
                '<section class="page-section" style="border-top:none;padding-top:var(--s-2);">\n'
                '  <form class="disease-lookup-form" data-disease-lookup method="get" action="">\n'
                '    <label class="disease-lookup-label" for="disease-mondo-input">MONDO disease ID</label>\n'
                '    <div class="disease-lookup-row">\n'
                '      <input id="disease-mondo-input" name="id" class="search-field code-id" type="search" '
                'placeholder="MONDO_0001734" pattern="^MONDO_[0-9]{7}$" maxlength="13" autocomplete="off" />\n'
                '      <button type="submit" class="btn-primary">Load disease</button>\n'
                '    </div>\n'
                '  </form>\n'
                f'  <div class="disease-viewer" data-disease-viewer data-views-base="./views/" '
                f'data-api-base="/api/disease" data-desk-href="../desk/index.html" '
                f'data-map-href="../map/index.html" data-paper-href="../paper/index.html" '
                f'data-site-url="{_e(public_base)}">\n'
                '    <div class="progress-surface" data-disease-viewer-loading>Loading disease view&hellip;</div>\n'
                '    <noscript><div class="progress-surface">JavaScript is required to view individual disease pages. '
                '<a href="../desk/index.html">Browse listed diseases &rarr;</a></div></noscript>\n'
                '  </div>\n'
                '</section>'
            ),
            built_at=built_at,
            site_url=site_url,
            github_repo=repo_slug,
            page_rel_path="disease/",
            extra_scripts=("disease_viewer.js",),
        ),
        "map/index.html": _render_shell_html(
            title="Claims map",
            active_nav="map",
            prefix="../",
            hero_html=(
                '<section class="hero-opening" style="padding-bottom:var(--s-3);">\n'
                '  <h1>Claims map</h1>\n'
                f'  <p class="hero-sub">{counts["nodes"]:,} nodes &middot; {counts["links"]:,} links &middot; '
                f'{counts["edges"]:,} strict multi-paper edges &middot; '
                f'{counts["l2_multi_paper_bundles"]:,} cross-paper collapsed (L2) multi-paper bundles.</p>\n'
                '</section>'
            ),
            body_html=(
                f'<section class="page-section" style="border-top:none;padding-top:var(--s-2);" data-claims-map data-total-links="{counts["links"]}">\n'
                '  <div class="section-head">\n'
                '    <h2>Inspect links, papers, and claims</h2>\n'
                f'    <span id="claims-map-count" class="muted" style="font-size:var(--text-sm);">Loading live map ({counts["links"]:,} strict links)...</span>\n'
                '  </div>\n'
                '  <div class="search-toolbar">\n'
                '    <div class="cmap-view-bar" role="group" aria-label="Claims map view">\n'
                '      <span class="cmap-view-label">View</span>\n'
                '      <div class="segmented-bar">\n'
                '        <button type="button" class="seg-tab" aria-pressed="true" data-cmap-view="bundle">Cross-paper collapsed (L2)</button>\n'
                '        <button type="button" class="seg-tab" aria-pressed="false" data-cmap-view="gene">Gene-unified (L1)</button>\n'
                '        <button type="button" class="seg-tab" aria-pressed="false" data-cmap-view="strict">Strict exact links (L0)</button>\n'
                '      </div>\n'
                '    </div>\n'
                '    <div class="segmented-bar" role="tablist" aria-label="Filter claims map links">\n'
                '      <button type="button" class="seg-tab" role="tab" aria-selected="true" data-cmap-tab="all">All</button>\n'
                '      <button type="button" class="seg-tab" role="tab" aria-selected="false" data-cmap-tab="edge">Edges: 2+ papers</button>\n'
                '      <button type="button" class="seg-tab" role="tab" aria-selected="false" data-cmap-tab="claim">Single-paper</button>\n'
                '      <button type="button" class="seg-tab" role="tab" aria-selected="false" data-cmap-tab="undirected">Associations, no direction</button>\n'
                '    </div>\n'
                '    <input id="claims-map-filter" class="search-field" type="search" placeholder="Filter by gene, disease, CURIE, or PMCID..." />\n'
                '  </div>\n'
                '  <div class="claims-ledger">\n'
                '    <div class="claims-ledger-dynamic" data-cmap-dynamic hidden></div>\n'
                '  </div>\n'
                f'  <div id="claims-map-empty" class="progress-surface map-empty-notice" data-cmap-empty data-total-links="{counts["links"]}" data-preview-cap="0" data-papers-href="../papers/index.html" data-download-href="#map-download" hidden></div>\n'
                '</section>\n'
                f'<section class="page-section">{stats_html}</section>\n'
                '<section class="page-section">\n'
                '  <h2>Query endpoints</h2>\n'
                '  <ul>\n'
                '    <li><a href="/api/search?q=TP53">/api/search</a> &mdash; full-text search across nodes, links, and claims</li>\n'
                '    <li><a href="/api/v1/diseases">/api/v1/diseases</a> &mdash; disease listing and counts</li>\n'
                '    <li><a href="/api/tiles/meta">/api/tiles/meta</a> &mdash; tiled map layout metadata</li>\n'
                '    <li><a href="/api/papers">/api/papers</a> &mdash; paginated paper listing</li>\n'
                '  </ul>\n'
                '</section>'
            ),
            built_at=built_at,
            site_url=site_url,
            github_repo=repo_slug,
            page_rel_path="map/",
            extra_scripts=("app.js",),
        ),
        "join/index.html": _render_shell_html(
            title="Join",
            active_nav="join",
            prefix="../",
            hero_html=(
                '<section class="hero-opening" style="padding-bottom:var(--s-3);">\n'
                '  <h1>Join</h1>\n'
                '  <p class="hero-sub">Follow the contribution guide to extract, check, and submit structured paper records.</p>\n'
                '</section>'
            ),
            body_html=(
                '<section class="page-section">\n'
                f'  <pre class="cli-pre"><code>{_e(join_cmd)}</code></pre>\n'
                '  <p><a class="btn-primary" href="../join.txt">Open join.txt</a></p>\n'
                '</section>'
            ),
            built_at=built_at,
            site_url=site_url,
            github_repo=repo_slug,
            page_rel_path="join/",
        ),
        "about/index.html": _render_shell_html(
            title="About",
            active_nav="about",
            prefix="../",
            hero_html=(
                '<section class="hero-opening" style="padding-bottom:var(--s-3);">\n'
                '  <h1>About</h1>\n'
                f'  <p class="hero-sub">{_e(SITE_NAME)} compiles structured biological claims under {_e(summary["license"])} with open-source tooling under MIT.</p>\n'
                '</section>'
            ),
            body_html=(
                f'<section class="page-section">{stats_html}</section>\n'
                '<section class="page-section">\n'
                '  <h2>Licensing &amp; provenance</h2>\n'
                '  <p>This thin shell serves summary pages directly from the read-only SQLite map snapshot without duplicating per-paper static files. '
                'Source quotes from restricted papers are excluded from API and HTML outputs.</p>\n'
                f'  <p>Build commit: <span class="code-id">{_e(summary["build_commit"])}</span></p>\n'
                '</section>'
            ),
            built_at=built_at,
            site_url=site_url,
            github_repo=repo_slug,
            page_rel_path="about/",
        ),
        "walkthrough/index.html": _render_shell_html(
            title="Walkthrough",
            active_nav="walkthrough",
            prefix="../",
            hero_html=(
                '<section class="hero-opening" style="padding-bottom:var(--s-3);">\n'
                '  <h1>Walkthrough</h1>\n'
                '  <p class="hero-sub">Example extraction workflow linking figures, experimental context, and structured claims.</p>\n'
                '</section>'
            ),
            body_html=(
                '<section class="page-section">\n'
                '  <p>Each entered paper records structured subjects, predicates, objects, direction, and experimental context verified against schema rules.</p>\n'
                '  <p><a class="btn-secondary-sm" href="../papers/index.html">Browse recent papers</a> '
                '<a class="btn-secondary-sm" href="../join.txt">Read join.txt</a></p>\n'
                '</section>'
            ),
            built_at=built_at,
            site_url=site_url,
            github_repo=repo_slug,
            page_rel_path="walkthrough/",
        ),
        "points/index.html": _render_shell_html(
            title="Leaderboard",
            active_nav="points",
            prefix="../",
            hero_html=(
                '<section class="hero-opening" style="padding-bottom:var(--s-3);">\n'
                '  <h1>Leaderboard</h1>\n'
                f'  <p class="hero-sub">Top {len(summary["top_contributors"])} of {counts["contributors"]:,} contributors ranked by entered papers and claims.</p>\n'
                '</section>'
            ),
            body_html=(
                '<section class="page-section" style="border-top:none;padding-top:var(--s-2);">\n'
                f'  {contributors_table}\n'
                '</section>'
            ),
            built_at=built_at,
            site_url=site_url,
            github_repo=repo_slug,
            page_rel_path="points/",
        ),
        "quests/index.html": _render_shell_html(
            title="Missions & Quests",
            active_nav="quests",
            prefix="../",
            hero_html=(
                '<section class="hero-opening" style="padding-bottom:var(--s-3);">\n'
                '  <h1>Missions &amp; Quests</h1>\n'
                '  <p class="hero-sub">Focused paper curation goals organized by disease and biological domain.</p>\n'
                '</section>'
            ),
            body_html=(
                '<section class="page-section">\n'
                f'  <p>Browse active coverage across {len(summary["diseases"]):,} listed diseases or start contributing using <code>join.txt</code>.</p>\n'
                '  <p><a class="btn-primary" href="../desk/index.html">View diseases</a> '
                '<a class="btn-secondary-sm" href="../join/index.html">Join instructions</a></p>\n'
                '</section>'
            ),
            built_at=built_at,
            site_url=site_url,
            github_repo=repo_slug,
            page_rel_path="quests/",
        ),
        "live/index.html": _render_shell_html(
            title="Live",
            active_nav="live",
            prefix="../",
            hero_html=(
                '<section class="hero-opening" style="padding-bottom:var(--s-3);">\n'
                '  <h1>Live</h1>\n'
                f'  <p class="hero-sub">Snapshot commit <span class="code-id">{_e(summary["build_commit"])}</span> &middot; '
                '<a href="/health">/health</a> &middot; <a href="/feeds/all.xml">Atom feed</a></p>\n'
                '</section>'
            ),
            body_html=(
                f'<section class="page-section">{stats_html}</section>\n'
                '<section class="page-section">\n'
                '  <h2>Most recent papers</h2>\n'
                f'  {recent_table_sub}\n'
                '</section>'
            ),
            built_at=built_at,
            site_url=site_url,
            github_repo=repo_slug,
            page_rel_path="live/",
        ),
        "desk/index.html": _render_shell_html(
            title="Diseases",
            active_nav="desk",
            prefix="../",
            hero_html=(
                '<section class="hero-opening" style="padding-bottom:var(--s-3);">\n'
                '  <h1>Diseases</h1>\n'
                f'  <p class="hero-sub">Showing {len(summary["diseases"]):,} diseases ordered by map claim coverage.</p>\n'
                '</section>'
            ),
            body_html=(
                '<section class="page-section" style="border-top:none;padding-top:var(--s-2);">\n'
                f'  {diseases_table}\n'
                '  <p class="muted">Full paginated disease list: <a href="/api/v1/diseases">/api/v1/diseases</a></p>\n'
                '</section>'
            ),
            built_at=built_at,
            site_url=site_url,
            github_repo=repo_slug,
            page_rel_path="desk/",
        ),
    }

    lastmod = _format_date_only(built_at)
    outputs: dict[str, str] = {
        **pages,
        "join.txt": join_txt,
        "robots.txt": robots_txt,
        "sitemap.xml": _render_sitemap_xml(list(SHELL_PAGE_PATHS), site_url=site_url, lastmod=lastmod),
        SITE_BUILD_MARKER: "a4b-thin-shell-build\n",
    }
    for rel, content in outputs.items():
        _write_shell_page(out_dir, resolved_out, rel, content)

    return {
        "out_dir": str(out_dir),
        "mode": "thin_shell",
        "built_at": built_at,
        "build_commit": summary["build_commit"],
        "counts": counts,
        "reviews": review_counts,
        "pages_written": list(SHELL_PAGE_PATHS),
        "recent_papers_count": len(summary["recent_papers"]),
        "diseases_count": len(summary["diseases"]),
        "top_contributors_count": len(summary["top_contributors"]),
    }


def _get_paper_by_pmid(
    map_db_path: Path,
    pmid_id: str,
    *,
    timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
    progress_steps: int = PROGRESS_HANDLER_STEPS,
) -> dict[str, Any] | None:
    match = PMID_RE.fullmatch(pmid_id)
    if match is None:
        return None
    digits = match.group(1)
    conn = open_ro_immutable(map_db_path)
    try:
        def _run() -> dict[str, Any] | None:
            paper_row = conn.execute(
                f"SELECT {paper_api._PAPER_SELECT_COLS} FROM papers "
                "WHERE paper_id = ? OR pmid = ? OR pmid = ? "
                "ORDER BY CASE WHEN paper_id = ? THEN 0 ELSE 1 END LIMIT 1",
                (pmid_id, digits, f"PMID:{digits}", pmid_id),
            ).fetchone()
            if paper_row is None:
                return None

            paper_id = str(paper_row["paper_id"])
            claim_rows = conn.execute(
                f"SELECT {paper_api._CLAIM_SELECT_COLS} FROM claims WHERE paper_id = ? ORDER BY claim_id ASC",
                (paper_id,),
            ).fetchall()
            claims = [paper_api._claim_row_to_dict(r) for r in claim_rows]

            node_ids = sorted({c["subject_id"] for c in claims} | {c["object_id"] for c in claims})
            nodes: dict[str, dict[str, Any]] = {}
            for i in range(0, len(node_ids), _IN_BATCH_SIZE):
                chunk = node_ids[i : i + _IN_BATCH_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                node_rows = conn.execute(
                    f"SELECT {paper_api._NODE_SELECT_COLS} FROM nodes "
                    f"WHERE node_id IN ({placeholders}) ORDER BY node_id ASC",
                    chunk,
                ).fetchall()
                for nr in node_rows:
                    nd = paper_api._node_row_to_dict(nr)
                    nodes[nd["node_id"]] = nd

            mp_claims: list[dict[str, Any]] = []
            if _table_exists(conn, "method_performance_claims"):
                mp_rows = conn.execute(
                    f"SELECT {paper_api._MP_CLAIM_SELECT_COLS} FROM method_performance_claims "
                    "WHERE paper_id = ? ORDER BY claim_id ASC",
                    (paper_id,),
                ).fetchall()
                mp_claims = [paper_api._mp_claim_row_to_dict(r) for r in mp_rows]

            two_paper_edges: list[dict[str, Any]] = []
            if _table_exists(conn, "two_paper_edges"):
                like_pat = f'%"{paper_api._escape_like(paper_id)}"%'
                edge_rows = conn.execute(
                    f"SELECT {paper_api._TWO_PAPER_EDGE_SELECT_COLS} FROM two_paper_edges "
                    "WHERE paper_ids_json LIKE ? ESCAPE '\\' ORDER BY edge_key ASC",
                    (like_pat,),
                ).fetchall()
                for er in edge_rows:
                    pids = [str(p) for p in json.loads(er["paper_ids_json"])]
                    if paper_id in pids:
                        two_paper_edges.append(paper_api._two_paper_edge_row_to_dict(er, pids))

            result = paper_api._paper_row_to_dict(paper_row)
            result["claims"] = claims
            result["nodes"] = nodes
            result["method_performance_claims"] = mp_claims
            result["two_paper_edge_count"] = len(two_paper_edges)
            result["two_paper_edges"] = two_paper_edges
            return result

        payload = run_with_progress_timeout(conn, _run, timeout_seconds=timeout_seconds, steps=progress_steps)
    finally:
        conn.close()

    if payload is not None:
        assert_no_quote_fields(payload)
    return payload


def _fetch_paper_detail(map_db_path: Path, paper_id: str) -> dict[str, Any] | None:
    if PMCID_RE.fullmatch(paper_id):
        return paper_api.get_paper(map_db_path, paper_id)
    if PMID_RE.fullmatch(paper_id):
        return _get_paper_by_pmid(map_db_path, paper_id)
    return None


def _direction_pill_class(direction: str) -> str:
    if direction in ("increase", "present"):
        return "direction-pill dir-increase"
    if direction == "decrease":
        return "direction-pill dir-decrease"
    return "direction-pill dir-neutral"


def _verification_pill(status: str, label: str) -> str:
    if status in ("reader_verified", "machine_verified"):
        return f'<span class="status-pill status-passed">{_e(label)}</span>'
    if status == "disputed":
        return f'<span class="status-pill status-refused">{_e(label)}</span>'
    return ""


def render_dynamic_paper_html(
    map_db_path: Path,
    pmcid: str,
    *,
    site_url: str = DEFAULT_SITE_URL,
    github_repo: str = DEFAULT_GITHUB_REPO,
) -> tuple[int, str]:
    """Render a server-side HTML page for one paper (`PMC...` or `PMID...`).

    Returns ``(404, html)`` if ``pmcid`` fails strict validation or is missing.
    Every dynamic value is HTML-escaped and quote fields are strictly rejected.
    """
    if not isinstance(pmcid, str) or not PAPER_ID_RE.fullmatch(pmcid):
        return (
            404,
            _render_not_found_html(
                heading="Paper not found",
                message="Invalid paper identifier. Expected PMC or PMID followed by 1 to 12 digits.",
                site_url=site_url,
                github_repo=github_repo,
                back_href="/papers/",
                back_label="Browse all papers",
            ),
        )

    detail = _fetch_paper_detail(Path(map_db_path), pmcid)
    if detail is None:
        return (
            404,
            _render_not_found_html(
                heading="Paper not found",
                message=f"No record found for {pmcid}.",
                site_url=site_url,
                github_repo=github_repo,
                back_href="/papers/",
                back_label="Browse all papers",
            ),
        )

    assert_no_quote_fields(detail)
    paper_id = str(detail["paper_id"])
    title = str(detail["title"])
    journal = detail.get("journal")
    year = detail.get("year")
    doi = detail.get("doi")
    license_txt = detail.get("license")
    access_status = detail.get("access_status")
    retracted = bool(detail.get("retracted"))
    contributor = detail.get("contributor_handle")
    claims = detail.get("claims") or []
    nodes = detail.get("nodes") or {}

    paper_id_q = url_quote(paper_id, safe="")
    viewer_href = f"/paper/?id={paper_id_q}"
    api_href = f"/api/paper/{paper_id_q}"
    feed_href = f"/feeds/paper/{paper_id_q}.xml"

    meta_pills: list[str] = [f'<span class="code-id paper-viewer-pmcid">{_e(paper_id)}</span>']
    if retracted:
        meta_pills.append('<span class="status-pill status-refused">x Retracted</span>')
    if journal:
        meta_pills.append(f'<span class="muted">{_e(journal)}</span>')
    if year is not None:
        meta_pills.append(f'<span class="muted">{_e(year)}</span>')
    if license_txt:
        meta_pills.append(f'<span class="status-pill status-pending">{_e(license_txt)}</span>')
    if access_status == "free_to_read_no_reuse":
        meta_pills.append('<span class="status-pill status-refused">No-reuse licence</span>')

    prov_parts: list[str] = []
    if isinstance(contributor, str) and contributor:
        if HANDLE_RE.fullmatch(contributor):
            contrib_q = url_quote(contributor, safe="")
            prov_parts.append(f'Contributor: <a class="code-id" href="/contributors/{_e(contrib_q)}/">{_e(contributor)}</a>')
        else:
            prov_parts.append(f'Contributor: <span class="code-id">{_e(contributor)}</span>')
    if doi:
        prov_parts.append(f"DOI: {_e(doi)}")
    prov_html = (
        f'<p class="paper-viewer-provenance muted">{" &middot; ".join(prov_parts)}</p>'
        if prov_parts
        else ""
    )

    action_links: list[str] = [
        f'<a class="btn-primary" href="{_e(viewer_href)}">Interactive viewer</a>',
        f'<a class="btn-secondary-sm" href="{_e(api_href)}">JSON API</a>',
        f'<a class="btn-secondary-sm" href="{_e(feed_href)}">Watch paper (Atom)</a>',
    ]
    safe_paper_url = safe_https_url(detail.get("url"))
    if safe_paper_url:
        action_links.append(
            f'<a class="btn-secondary-sm" href="{_e(safe_paper_url)}" target="_blank" rel="noopener noreferrer">Source paper</a>'
        )
    if PMCID_RE.fullmatch(paper_id):
        epmc_url = f"https://europepmc.org/article/PMC/{paper_id}"
        action_links.append(
            f'<a class="btn-secondary-sm" href="{_e(epmc_url)}" target="_blank" rel="noopener noreferrer">Europe PMC</a>'
        )
    else:
        pmid_m = PMID_RE.fullmatch(paper_id)
        if pmid_m:
            pm_url = f"https://pubmed.ncbi.nlm.nih.gov/{pmid_m.group(1)}/"
            action_links.append(
                f'<a class="btn-secondary-sm" href="{_e(pm_url)}" target="_blank" rel="noopener noreferrer">PubMed</a>'
            )

    retract_banner = (
        '<div class="paper-viewer-retracted-banner">'
        "<strong>Retracted paper:</strong> Extracted claims are preserved for record-keeping only."
        "</div>\n"
        if retracted
        else ""
    )

    claim_cards: list[str] = []
    for cl in claims:
        subj_id = str(cl.get("subject_id") or "")
        obj_id = str(cl.get("object_id") or "")
        subj_label = str((nodes.get(subj_id) or {}).get("label") or subj_id)
        obj_label = str((nodes.get(obj_id) or {}).get("label") or obj_id)
        pred_label = str(cl.get("predicate_label") or str(cl.get("predicate") or "").replace("_", " "))
        sentence = f"{subj_label} {pred_label} {obj_label}".strip()
        direction = str(cl.get("direction") or "not_stated")
        dir_label = str(cl.get("direction_label") or direction.replace("_", " "))
        ver_status = str(cl.get("verification_status") or "unverified")
        ver_label = str(cl.get("verification_status_label") or ver_status.replace("_", " "))
        loc_parts = [p for p in (cl.get("locator_section"), cl.get("locator_figure_or_table")) if p]
        ctx_parts = [p for p in (cl.get("disease_context"), cl.get("tissue_context"), cl.get("cell_type_context"), cl.get("taxon")) if p]
        summary_html = (
            f'<span class="paper-viewer-claim-summary muted">{_e(" · ".join(loc_parts))}</span>'
            if loc_parts
            else ""
        )
        detail_items: list[str] = []
        if cl.get("claim_id"):
            detail_items.append(f'<dt>Claim ID:</dt><dd><span class="code-id">{_e(cl["claim_id"])}</span></dd>')
        if ctx_parts:
            detail_items.append(f'<dt>Context:</dt><dd>{_e(" · ".join(str(x) for x in ctx_parts))}</dd>')
        if cl.get("significance_label") and cl.get("significance") not in (None, "not_reported"):
            detail_items.append(f'<dt>Significance:</dt><dd>{_e(cl["significance_label"])}</dd>')
        if cl.get("claim_type"):
            detail_items.append(f'<dt>Claim type:</dt><dd>{_e(str(cl["claim_type"]).replace("_", " "))}</dd>')
        if cl.get("study_design"):
            detail_items.append(f'<dt>Study design:</dt><dd>{_e(str(cl["study_design"]).replace("_", " "))}</dd>')
        details_html = (
            '<details class="paper-viewer-claim-details"><summary>Evidence &amp; details</summary>'
            f'<dl class="paper-viewer-detail-list">{"".join(detail_items)}</dl></details>'
            if detail_items
            else ""
        )
        claim_cards.append(
            '<article class="paper-viewer-claim">'
            f'<p class="paper-viewer-sentence">{_e(sentence)}</p>'
            '<div class="paper-viewer-claim-head">'
            f'<span class="{_e(_direction_pill_class(direction))}">{_e(dir_label)}</span>'
            f'{_verification_pill(ver_status, ver_label)}'
            f"{summary_html}"
            "</div>"
            f"{details_html}"
            "</article>"
        )

    claims_html = (
        f'<div class="paper-viewer-claims-list">{"".join(claim_cards)}</div>'
        if claim_cards
        else '<div class="progress-surface">No extracted claims recorded for this paper.</div>'
    )

    hero_html = (
        '<section class="hero-opening" style="padding-bottom:var(--s-3);">\n'
        '  <p class="eyebrow"><a href="/papers/">&larr; All papers</a></p>\n'
        f'  <h1>{_e(paper_id)}</h1>\n'
        f'  <p class="hero-sub">{len(claims):,} extracted {"claim" if len(claims) == 1 else "claims"}</p>\n'
        '</section>'
    )
    body_html = (
        '<section class="page-section" style="border-top:none;padding-top:var(--s-2);">\n'
        f'  {retract_banner}'
        '  <article class="paper-viewer-header">\n'
        f'    <div class="paper-viewer-meta-row">{" ".join(meta_pills)}</div>\n'
        f'    <h2 class="paper-viewer-title">{_e(title)}</h2>\n'
        f'    {prov_html}\n'
        f'    <div class="paper-viewer-actions">{" ".join(action_links)}</div>\n'
        '  </article>\n'
        '  <section class="paper-viewer-claims-section">\n'
        f'    <h2>Claims ({len(claims):,})</h2>\n'
        f'    {claims_html}\n'
        '  </section>\n'
        '</section>'
    )
    page_html = _render_shell_html(
        title=f"{paper_id} - {title}",
        active_nav="papers",
        prefix="/",
        hero_html=hero_html,
        body_html=body_html,
        built_at=str(detail.get("added_at") or ""),
        site_url=site_url,
        github_repo=github_repo,
        page_rel_path=f"papers/{paper_id}/",
        extra_feed_links=((f"Watch {paper_id} (Atom)", feed_href),),
    )
    return (200, page_html)


def render_dynamic_contributor_html(
    map_db_path: Path,
    handle: str,
    *,
    site_url: str = DEFAULT_SITE_URL,
    github_repo: str = DEFAULT_GITHUB_REPO,
) -> tuple[int, str]:
    """Render a server-side HTML profile page for one contributor handle.

    Returns ``(404, html)`` if ``handle`` fails strict login validation or is missing.
    Every dynamic value is HTML-escaped.
    """
    if not isinstance(handle, str) or not HANDLE_RE.fullmatch(handle):
        return (
            404,
            _render_not_found_html(
                heading="Contributor not found",
                message="Invalid contributor handle.",
                site_url=site_url,
                github_repo=github_repo,
                back_href="/points/",
                back_label="Back to leaderboard",
            ),
        )

    detail = paper_api.get_contributor(Path(map_db_path), handle, limit=100, offset=0)
    if detail is None:
        return (
            404,
            _render_not_found_html(
                heading="Contributor not found",
                message=f"No entered papers found for {handle}.",
                site_url=site_url,
                github_repo=github_repo,
                back_href="/points/",
                back_label="Back to leaderboard",
            ),
        )

    assert_no_quote_fields(detail)
    stored_handle = str(detail["contributor_handle"])
    paper_count = int(detail["paper_count"])
    total_claims = int(detail["total_claims"])
    papers = detail.get("papers") or []
    handle_q = url_quote(stored_handle, safe="")
    api_href = f"/api/contributor/{handle_q}"

    rows_html: list[str] = []
    for p in papers:
        pid = str(p["paper_id"])
        pid_q = url_quote(pid, safe="")
        retract_pill = ' <span class="status-pill status-refused">Retracted</span>' if p.get("retracted") else ""
        meta_bits = [b for b in (p.get("journal"), str(p["year"]) if p.get("year") is not None else "") if b]
        meta_txt = " &middot; ".join(_e(b) for b in meta_bits)
        rows_html.append(
            "<tr>"
            f'<td><a class="code-id" href="/papers/{_e(pid_q)}/">{_e(pid)}</a></td>'
            f'<td><a href="/paper/?id={_e(pid_q)}">{_e(p["title"])}</a>{retract_pill}'
            + (f'<div class="muted" style="font-size:var(--text-sm);">{meta_txt}</div>' if meta_txt else "")
            + "</td>"
            f'<td>{int(p["claim_count"]):,}</td>'
            "</tr>"
        )

    more_note = ""
    if paper_count > len(papers):
        more_note = (
            f'<p class="muted">Showing {len(papers):,} of {paper_count:,} papers. '
            f'Paginate all entries at <a href="{_e(api_href)}?limit=100&amp;offset=100">{_e(api_href)}</a>.</p>'
        )

    gh_link = ""
    if HANDLE_RE.fullmatch(stored_handle) and "--" not in stored_handle:
        gh_link = (
            f' &middot; <a href="https://github.com/{_e(handle_q)}" target="_blank" rel="noopener noreferrer">GitHub profile</a>'
        )

    hero_html = (
        '<section class="hero-opening" style="padding-bottom:var(--s-3);">\n'
        '  <p class="eyebrow"><a href="/points/">&larr; Leaderboard</a></p>\n'
        f'  <h1>{_e(stored_handle)}</h1>\n'
        f'  <p class="hero-sub">{paper_count:,} {"paper" if paper_count == 1 else "papers"} &middot; '
        f'{total_claims:,} {"claim" if total_claims == 1 else "claims"}{gh_link} &middot; '
        f'<a href="{_e(api_href)}">JSON API</a></p>\n'
        '</section>'
    )
    body_html = (
        '<section class="page-section" style="border-top:none;padding-top:var(--s-2);">\n'
        '  <div class="table-surface">\n'
        '    <table class="clean-table">\n'
        '      <thead><tr><th>ID</th><th>Title</th><th>Claims</th></tr></thead>\n'
        f'      <tbody>{"".join(rows_html)}</tbody>\n'
        '    </table>\n'
        '  </div>\n'
        f'  {more_note}\n'
        '</section>'
    )
    page_html = _render_shell_html(
        title=stored_handle,
        active_nav="contributors",
        prefix="/",
        hero_html=hero_html,
        body_html=body_html,
        built_at="",
        site_url=site_url,
        github_repo=github_repo,
        page_rel_path=f"contributors/{stored_handle}/",
    )
    return (200, page_html)
