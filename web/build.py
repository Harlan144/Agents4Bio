"""Static site and single-file mobile specimen builder for Agents for Biology.

Built on the Smoky Electric layout with the canonical 5-colour palette:
  - Near-black      #0B0C10 (page ground)
  - Dark blue-gray  #1F2833 (surfaces, cards, lines)
  - Light gray      #C5C6C7 (text)
  - Bright aqua     #66FCF1 (primary accent: links, join line, live marks, multi-paper edges)
  - Muted teal      #45A29E (secondary accent, hover, chart lines, single-paper claims)
All extra tints/shades are linear interpolations within these five colours (zero new hues).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from jsonschema import Draft202012Validator
import yaml


def _ensure_src_on_path(repo_root: Path) -> None:
    src_dir = repo_root / "src"
    src = str(src_dir)
    if src_dir.is_dir() and src not in sys.path:
        sys.path.insert(0, src)


_ensure_src_on_path(Path(__file__).resolve().parents[1])

from a4b._formatting import (  # noqa: E402
    PUBLIC_SITE_URL,
    claim_direction_text as _shared_claim_direction_text,
    extract_entity_label as _extract_entity_label,
    format_context_summary as _format_context_summary,
    link_variant_note as _link_variant_note,
    load_node_ids as _load_node_ids,
    node_modality_suffix as _node_modality_suffix,
    public_site_url as _shared_public_site_url,
    safe_https_url as _safe_https_url,
    shorten as _shorten,
)


def _load_sibling_bootstrap(stem: str) -> Any:
    target = Path(__file__).resolve().with_name(f"{stem}.py")
    if target.is_symlink() or not target.is_file():
        raise FileNotFoundError(f"required web module missing: {target}")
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
    web_pkg = sys.modules.get("web")
    if web_pkg is not None:
        web_paths = [Path(p).resolve() for p in (getattr(web_pkg, "__path__", None) or ())]
        if resolved.parent in web_paths and pkg_name not in sys.modules:
            sys.modules[pkg_name] = mod
    spec.loader.exec_module(mod)
    return mod


_sc = _load_sibling_bootstrap("site_common")
load_sibling_module = _sc.load_sibling_module
load_web_module_from_root = _sc.load_web_module_from_root

_sd = load_sibling_module(__file__, "site_data")
_home = load_sibling_module(__file__, "home_pages")
_map = load_sibling_module(__file__, "map_pages")
_papers = load_sibling_module(__file__, "papers_pages")
_live = load_sibling_module(__file__, "live_pages")
_points = load_sibling_module(__file__, "points_pages")
_contrib = load_sibling_module(__file__, "contributor_pages")
_quests = load_sibling_module(__file__, "quests_pages")
_desk = load_sibling_module(__file__, "desk_pages")
_info = load_sibling_module(__file__, "info_pages")

SPONSOR_CONTACT_EMAIL = "harlanstevens144@gmail.com"


def _load_gamification() -> Any:
    return load_sibling_module(__file__, "gamification")


def _load_contributors() -> Any:
    return _sc._load_contributors()


def _load_web_builder_module(repo_root: Path, stem: str, label: str) -> Any:
    mod_path = repo_root / "web" / f"{stem}.py"
    if mod_path.is_symlink() or not mod_path.is_file():
        raise FileNotFoundError(f"required {label} missing: {mod_path}")
    mod_key = hashlib.sha256(str(mod_path.resolve()).encode("utf-8")).hexdigest()[:12]
    mod_name = f"_a4b_web_{stem}_{mod_key}"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"unable to load {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_map_network_module(repo_root: Path) -> Any:
    """Load `web/map_network.py` cleanly by file path without mutating `sys.path`."""
    return _load_web_builder_module(repo_root, "map_network", "map network builder")


def _load_paper_pages_module(repo_root: Path) -> Any:
    """Load `web/paper_pages.py` cleanly by file path without mutating `sys.path`."""
    return _load_web_builder_module(repo_root, "paper_pages", "paper pages builder")


def _load_disease_pages_module(repo_root: Path) -> Any:
    """Load `web/disease_pages.py` cleanly by file path without mutating `sys.path`."""
    return _load_web_builder_module(repo_root, "disease_pages", "disease pages builder")


def _load_concept_pages_module(repo_root: Path) -> Any:
    """Load `web/concept_pages.py` cleanly by file path without mutating `sys.path`."""
    return _load_web_builder_module(repo_root, "concept_pages", "concept pages builder")


_gamification = _load_gamification()
_is_valid_api_node_id = _load_node_ids().is_valid_node_id
_contributors_mod = _load_contributors()

# Shared constants and template helpers re-exported for existing callers/tests.
AGENT_TOOLS = _sc.AGENT_TOOLS
BASE_PALETTE_HEXES = _sc.BASE_PALETTE_HEXES
CANDIDATE_THEMES = _sc.CANDIDATE_THEMES
CHECK_COMMAND = _sc.CHECK_COMMAND
DEFAULT_GITHUB_REPO = _sc.DEFAULT_GITHUB_REPO
DEFAULT_MAP_RELEASE_TAG = _sc.DEFAULT_MAP_RELEASE_TAG
DEFAULT_PUBLIC_GITHUB_REPO = _sc.DEFAULT_PUBLIC_GITHUB_REPO
DEFAULT_SITE_URL = _sc.DEFAULT_SITE_URL
DEMO_PAPER_IDS = _sc.DEMO_PAPER_IDS
DEPTH_LABELS = _sc.DEPTH_LABELS
DOI_RE = _sc.DOI_RE
FONT_SPECS = _sc.FONT_SPECS
GITHUB_LOGIN_RE = _sc.GITHUB_LOGIN_RE
GITHUB_REPO_RE = _sc.GITHUB_REPO_RE
GITHUB_SPONSORS_ENABLED = _sc.GITHUB_SPONSORS_ENABLED
GITHUB_SPONSORS_URL = _sc.GITHUB_SPONSORS_URL
GITHUB_USERNAME_RE = _sc.GITHUB_USERNAME_RE
KNOWN_MODELS = _sc.KNOWN_MODELS
KOFI_URL = _sc.KOFI_URL
LEADERBOARD_EXCLUDED_CONTRIBUTORS = _sc.LEADERBOARD_EXCLUDED_CONTRIBUTORS
LICENCE_DISPLAY_MAX = _desk.LICENCE_DISPLAY_MAX
MAP_OBSERVED_CLAIMS_PER_ROW = _sc.MAP_OBSERVED_CLAIMS_PER_ROW
MAP_OBSERVED_EDGE_CAP = _sc.MAP_OBSERVED_EDGE_CAP
MAP_PREVIEW_CLAIMS_PER_PAPER = _sc.MAP_PREVIEW_CLAIMS_PER_PAPER
MAP_PREVIEW_DATASETS_PER_PAPER = _sc.MAP_PREVIEW_DATASETS_PER_PAPER
MAP_PREVIEW_LINK_CAP = _sc.MAP_PREVIEW_LINK_CAP
MAP_PREVIEW_PAPERS_PER_LINK = _sc.MAP_PREVIEW_PAPERS_PER_LINK
MAP_SEARCH_INDEX_CAP = _sc.MAP_SEARCH_INDEX_CAP
MAP_SQLITE_FILENAME = _sc.MAP_SQLITE_FILENAME
MAP_SQLITE_SHA256_FILENAME = _sc.MAP_SQLITE_SHA256_FILENAME
META_DESCRIPTION = _sc.META_DESCRIPTION
MILESTONE_LADDER = _sc.MILESTONE_LADDER
MODEL_FAMILIES = _sc.MODEL_FAMILIES
OBSERVED_IN_DISEASE_LABEL = _sc.OBSERVED_IN_DISEASE_LABEL
OG_IMAGE_REL = _sc.OG_IMAGE_REL
PLAIN_JSON_FILE_RE = _sc.PLAIN_JSON_FILE_RE
PLAYBOOK_TEXT_ENDPOINTS = _sc.PLAYBOOK_TEXT_ENDPOINTS
SAFE_ENTRY_REL_RE = _sc.SAFE_ENTRY_REL_RE
SAFE_PMCID_RE = _sc.SAFE_PMCID_RE
SAFE_REVIEW_FILE_RE = _sc.SAFE_REVIEW_FILE_RE
SAFE_SLUG_RE = _sc.SAFE_SLUG_RE
SAMPLE_AGENT_STRIP_ROWS = _sc.SAMPLE_AGENT_STRIP_ROWS
SAMPLE_LEADERBOARD_ROWS = _sc.SAMPLE_LEADERBOARD_ROWS
SITE_BUILD_MARKER = _sc.SITE_BUILD_MARKER
SITE_NAME = _sc.SITE_NAME
STRIKING_SIMPLE_TOKENS = _sc.STRIKING_SIMPLE_TOKENS
VERDICT_LABELS = _sc.VERDICT_LABELS

_AVATAR_PALETTES = _sc._AVATAR_PALETTES
_BUILT_AT_ISO_RE = _sc._BUILT_AT_ISO_RE
_KNOWN_MODEL_BY_KEY = _sc._KNOWN_MODEL_BY_KEY
_MODEL_CONTEXT_SUFFIX_RE = _sd._MODEL_CONTEXT_SUFFIX_RE
_MODEL_QUANT_SUFFIX_RE = _sd._MODEL_QUANT_SUFFIX_RE
_PRIORITY_MAP_STAT_KEYS = _map._PRIORITY_MAP_STAT_KEYS
_PROFILE_COUNT_FIELDS = _sd._PROFILE_COUNT_FIELDS
_SKIP_FALLBACK_STAT_KEYS = _map._SKIP_FALLBACK_STAT_KEYS
_TWO_MODEL_SPLIT_RE = _sd._TWO_MODEL_SPLIT_RE
_TWO_PAPER_RULE_DISPLAY = _map._TWO_PAPER_RULE_DISPLAY
_UNDISCLOSED_MODEL_VALUES = _sd._UNDISCLOSED_MODEL_VALUES

e = _sc.e
get_template_env = _sc.get_template_env
render_template = _sc.render_template

# Shared component / shell helpers.
_canonical_page_url = _sc._canonical_page_url
_contributor_avatar_html = _sc._contributor_avatar_html
_contributor_avatar_svg = _sc._contributor_avatar_svg
_contributor_link_html = _sc._contributor_link_html
_contributor_slug_map = _sc._contributor_slug_map
_count_figure_papers = _sc._count_figure_papers
_depth_summary_text = _sc._depth_summary_text
_font_face_css = _sc._font_face_css
_format_build_date_only = _sc._format_build_date_only
_format_built_at_iso = _sc._format_built_at_iso
_github_profile_url = _sc._github_profile_url
_github_repo_slug = _sc._github_repo_slug
_human_bytes = _sc._human_bytes
_join_line = _sc._join_line
_join_prompt_batch = _sc._join_prompt_batch
_join_prompt_single = _sc._join_prompt_single
_load_favicon_assets = _sc._load_favicon_assets
_map_sqlite_download_url = _sc._map_sqlite_download_url
_multi_paper_clause = _sc._multi_paper_clause
_og_image_rel_for_assets = _sc._og_image_rel_for_assets
_paper_title_html = _sc._paper_title_html
_parse_built_at_utc = _sc._parse_built_at_utc
_plural = _sc._plural
_public_site_url = _sc._public_site_url
_render_depth_badge = _sc._render_depth_badge
_render_excluded_entries_notice = _sc._render_excluded_entries_notice
_render_feed_bar = _sc._render_feed_bar
_render_join_box = _sc._render_join_box
_render_map_download_card = _sc._render_map_download_card
_render_observed_disease_section = _sc._render_observed_disease_section
_render_provenance_card = _sc._render_provenance_card
_render_robots_txt = _sc._render_robots_txt
_render_share_bar = _sc._render_share_bar
_render_shell = _sc._render_shell
_render_sitemap_xml = _sc._render_sitemap_xml
_render_staged_milestone_card = _sc._render_staged_milestone_card
_render_unreadable_metadata_notice = _sc._render_unreadable_metadata_notice
_render_what_you_can_ask_section = _sc._render_what_you_can_ask_section
_render_worked_example = _sc._render_worked_example
_repo_root = _sc._repo_root
_safe_entry_rel = _sc._safe_entry_rel
_sitemap_lastmod = _sc._sitemap_lastmod
_staged_milestone_state = _sc._staged_milestone_state
_twitter_intent_url = _sc._twitter_intent_url
_xml_escape = _sc._xml_escape

# Data / schema validation / export loading helpers.
_cached_export_validator_pair = _sd._cached_export_validator_pair
_cached_sub_schema_validator_pair = _sd._cached_sub_schema_validator_pair
_check_finite = _sd._check_finite
_check_layers_and_sources = _sd._check_layers_and_sources
_check_non_negative_int = _sd._check_non_negative_int
_check_safe_out_dir = _sd._check_safe_out_dir
_classify_agent_tool = _sd._classify_agent_tool
_classify_model = _sd._classify_model
_classify_model_family = _sd._classify_model_family
_export_validator = _sd._export_validator
_extract_disease_context_claims = _sd._extract_disease_context_claims
_extract_disease_open_questions = _sd._extract_disease_open_questions
_extract_gene_only_claims = _sd._extract_gene_only_claims
_extract_observed_disease_edges = _sd._extract_observed_disease_edges
_fast_schema_iter_errors = _sd._fast_schema_iter_errors
_format_provenance_labels = _sd._format_provenance_labels
_is_undisclosed_model_text = _sd._is_undisclosed_model_text
_load_json_strict = _sd._load_json_strict
_load_map_release_meta = _sd._load_map_release_meta
_load_papers_metadata = _sd._load_papers_metadata
_load_source_licence_table = _sd._load_source_licence_table
_merge_unreadable_entries = _sd._merge_unreadable_entries
_normalize_paper_doi = _sd._normalize_paper_doi
_points_validator = _sd._points_validator
_read_datasets_txt_from_docs = _sd._read_datasets_txt_from_docs
_read_join_txt_from_docs = _sd._read_join_txt_from_docs
_read_playbook_text_endpoints = _sd._read_playbook_text_endpoints
_resolve_papers_root = _sd._resolve_papers_root
_safe_entry_dir = _sd._safe_entry_dir
_strip_real_paper_quotes = _sd._strip_real_paper_quotes
_sub_schema_validator = _sd._sub_schema_validator
_sub_schema_validator_pair = _sd._sub_schema_validator_pair
_timestamp_utc = _sd._timestamp_utc
_validate_claims_map_doc = _sd._validate_claims_map_doc
_validate_contributors_doc = _sd._validate_contributors_doc
_validate_paper_reviews_doc = _sd._validate_paper_reviews_doc
_validate_points_doc = _sd._validate_points_doc
_validate_quests_doc = _sd._validate_quests_doc
load_checked_export = _sd.load_checked_export
load_validated_walkthrough = _sd.load_validated_walkthrough

# Per-page builders and helpers.
_render_agent_strip = _home._render_agent_strip
_render_home_active_quest_card = _home._render_home_active_quest_card
_render_home_body = _home._render_home_body
_render_home_hero = _home._render_home_hero
_render_walkthrough_cinema = _home._render_walkthrough_cinema

_can_render_claim_quote = _map._can_render_claim_quote
_claim_direction_text = _map._claim_direction_text
_fmt_stat_entry = _map._fmt_stat_entry
_fmt_stat_scalar = _map._fmt_stat_scalar
_focal_display_labels = _map._focal_display_labels
_format_recomputed_support_html_text = _map._format_recomputed_support_html_text
_format_reported_stats_summary = _map._format_reported_stats_summary
_is_observational_link = _map._is_observational_link
_map_link_sort_key = _map._map_link_sort_key
_order_focal_ring = _map._order_focal_ring
_render_claim_evidence_details = _map._render_claim_evidence_details
_render_claims_map_body = _map._render_claims_map_body
_render_claims_map_focal_svg = _map._render_claims_map_focal_svg
_render_claims_map_hero = _map._render_claims_map_hero
_render_claims_map_network_stage = _map._render_claims_map_network_stage
_render_disease_context_section = _map._render_disease_context_section
_render_disease_open_questions_section = _map._render_disease_open_questions_section
_render_gene_only_section = _map._render_gene_only_section
_render_map_independence_section = _map._render_map_independence_section
_render_two_paper_edges_section = _map._render_two_paper_edges_section
_select_focal_nodes = _map._select_focal_nodes
_select_map_preview_links = _map._select_map_preview_links
_wrap_focal_label = _map._wrap_focal_label

_render_paper_reviews_cell = _papers._render_paper_reviews_cell
_render_papers_body = _papers._render_papers_body
_render_papers_hero = _papers._render_papers_hero

_collect_cumulative_timeline = _live._collect_cumulative_timeline
_load_in_progress_doc = _live._load_in_progress_doc
_render_cumulative_timeline_card = _live._render_cumulative_timeline_card
_render_live_body = _live._render_live_body
_render_live_hero = _live._render_live_hero

_leaderboard_rows = _points._leaderboard_rows
_render_points_accountability_section = _points._render_points_accountability_section
_render_points_body = _points._render_points_body
_render_points_hero = _points._render_points_hero
_render_points_table_block = _points._render_points_table_block

_award_icon_svg = _contrib._award_icon_svg
_contributor_awards = _contrib._contributor_awards
_contributor_next_milestone = _contrib._contributor_next_milestone
_md_escape = _contrib._md_escape
_render_contributor_body = _contrib._render_contributor_body
_render_contributor_checks_box = _contrib._render_contributor_checks_box
_render_contributor_hero = _contrib._render_contributor_hero
_sanitize_badge_label = _contrib._sanitize_badge_label

_render_quest_card = _quests._render_quest_card
_render_quest_contributor_wall = _quests._render_quest_contributor_wall
_render_quests_body = _quests._render_quests_body
_render_quests_hero = _quests._render_quests_hero
_resolve_quests_doc = _quests._resolve_quests_doc

_display_licence = _desk._display_licence
_normalise_licence = _desk._normalise_licence
_render_desk_body = _desk._render_desk_body
_render_desk_hero = _desk._render_desk_hero

_load_registry_about_counts = _info._load_registry_about_counts
_render_about_body = _info._render_about_body
_render_about_hero = _info._render_about_hero
_render_join_body = _info._render_join_body
_render_join_hero = _info._render_join_hero
_render_markdown_doc = _info._render_markdown_doc
_render_md_bold = _info._render_md_bold
_render_md_inline = _info._render_md_inline
_render_support_hero = _info._render_support_hero
_render_walkthrough_hero = _info._render_walkthrough_hero
_render_walkthrough_page_body = _info._render_walkthrough_page_body


def _render_support_body(
    *,
    contact_email: str | None = None,
    github_sponsors_enabled: bool | None = None,
) -> str:
    return _info._render_support_body(
        contact_email=SPONSOR_CONTACT_EMAIL if contact_email is None else contact_email,
        github_sponsors_enabled=(
            GITHUB_SPONSORS_ENABLED if github_sponsors_enabled is None else github_sponsors_enabled
        ),
    )


def build_first_slice(
    export_dir: str | Path,
    out_dir: str | Path,
    repo_root: Path | None = None,
    theme: str = "striking_simple",
    built_at: str | None = None,
    site_url: str = DEFAULT_SITE_URL,
    github_repo: str = DEFAULT_GITHUB_REPO,
    enable_alpha_service: bool = False,
    claims_map_override: Path | None = None,
    in_progress_json: str | Path | None = None,
    map_release_meta: str | Path | None = None,
    papers_root: str | Path | None = None,
    skip_git_history: bool = False,
    quests_path: str | Path | None = None,
    cache_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Validate `export_dir` + KAN-163 fixture and write the multi-page static site into `out_dir`."""
    if theme not in CANDIDATE_THEMES:
        raise ValueError(f"unknown theme {theme!r}; expected one of {sorted(CANDIDATE_THEMES)}")

    root = repo_root or _repo_root()
    exp_path = Path(export_dir)
    out_path = Path(out_dir)
    _check_safe_out_dir(out_path, root, exp_path)
    if out_path.exists():
        if out_path.is_symlink() or not out_path.is_dir():
            raise ValueError(f"refusing to overwrite non-directory or symlink {out_path}")
        if any(out_path.iterdir()) and not (out_path / SITE_BUILD_MARKER).is_file():
            raise ValueError(
                f"refusing to overwrite non-empty directory {out_path} lacking {SITE_BUILD_MARKER}"
            )

    export = load_checked_export(exp_path, root, claims_map_override=claims_map_override)
    quests_doc = _resolve_quests_doc(
        export, root, quests_path=quests_path, papers_root=None if skip_git_history else papers_root
    )
    in_progress = _load_in_progress_doc(Path(in_progress_json)) if in_progress_json is not None else None
    release_meta = _load_map_release_meta(Path(map_release_meta)) if map_release_meta is not None else None
    load_validated_walkthrough(root)
    join_txt_content = _read_join_txt_from_docs(root)
    datasets_txt_content = _read_datasets_txt_from_docs(root)
    playbook_txt_endpoints = _read_playbook_text_endpoints(root)

    assets_src = root / "web" / "assets"
    og_image_rel = _og_image_rel_for_assets(assets_src)
    if not (assets_src / "pmc9556320_fig2.png").is_file():
        raise FileNotFoundError(f"required walkthrough figure image not found: {assets_src / 'pmc9556320_fig2.png'}")
    fonts_src = assets_src / "fonts"
    font_css = _font_face_css(fonts_src, inline_data_uri=False)
    _, brand_icon_svg = _load_favicon_assets(assets_src)
    stamp = _timestamp_utc(built_at)

    if out_path.exists():
        shutil.rmtree(out_path)
    out_path.mkdir(parents=True, exist_ok=True)
    shutil.copytree(assets_src, out_path / "assets")
    (out_path / "assets" / "tokens.css").write_text(
        font_css + CANDIDATE_THEMES[theme]["tokens"].strip() + "\n",
        encoding="utf-8",
    )

    points_doc = export["points"]
    named_rows = [r for r in points_doc["rows"] if r["contributor"] is not None] if points_doc is not None else []
    contributor_slugs = _contributor_slug_map([r["contributor"] for r in named_rows])
    profiles_by_cf: dict[str, dict[str, Any]] = {}
    if export.get("contributors") is not None:
        profiles_by_cf = {
            prof["contributor"].casefold(): prof for prof in export["contributors"]["contributors"]
        }
    resolved_papers_dir = _resolve_papers_root(exp_path, root, papers_root)
    shared_yaml_cache: dict[Path, Any] = {}
    papers_meta = _load_papers_metadata(
        export, resolved_papers_dir, root, yaml_cache=shared_yaml_cache, cache_dir=cache_dir
    )
    unlisted_models = papers_meta.get("unlisted_models") or {}
    if unlisted_models:
        summary = ", ".join(
            f"{name!r}: {cnt}"
            for name, cnt in sorted(unlisted_models.items(), key=lambda kv: (-kv[1], kv[0]))
        )
        print(f"build_first_slice: unlisted provenance.model values ({len(unlisted_models)}): {summary}")
    timeline = _collect_cumulative_timeline(export, resolved_papers_dir, skip_git_history=skip_git_history)
    if skip_git_history:
        paper_timestamps, git_ts_available = {}, False
    elif cache_dir is not None:
        _ensure_src_on_path(root)
        from a4b._build_cache import collect_paper_first_commit_timestamps_cached

        paper_timestamps, git_ts_available = collect_paper_first_commit_timestamps_cached(
            resolved_papers_dir, cache_dir
        )
    else:
        paper_timestamps, git_ts_available = _gamification.collect_paper_first_commit_timestamps(resolved_papers_dir)
    fallback_ts = max(paper_timestamps.values()) if paper_timestamps else None
    ref_ts = _gamification.parse_built_at_epoch(stamp, fallback_ts=fallback_ts)
    rolling_windows = {
        "30d": _gamification.compute_rolling_leaderboard_rows(
            export.get("contributors"),
            paper_timestamps,
            reference_ts=ref_ts,
            window_days=30,
            excluded_cf=LEADERBOARD_EXCLUDED_CONTRIBUTORS,
        ),
        "7d": _gamification.compute_rolling_leaderboard_rows(
            export.get("contributors"),
            paper_timestamps,
            reference_ts=ref_ts,
            window_days=7,
            excluded_cf=LEADERBOARD_EXCLUDED_CONTRIBUTORS,
        ),
        "git_available": git_ts_available,
    }
    topic_leads = _gamification.compute_topic_lead_curators(
        export,
        excluded_cf=LEADERBOARD_EXCLUDED_CONTRIBUTORS,
    )
    weekly_streaks = _gamification.compute_contributor_weekly_streaks(
        export.get("contributors"),
        paper_timestamps,
        reference_ts=ref_ts,
        git_available=git_ts_available,
    )
    cross_paper_insights = _gamification.compute_cross_paper_insights(export)
    figure_counts_by_cf = {
        cf: _count_figure_papers(cb["depth_counts"])
        for cf, cb in papers_meta["by_contributor_cf"].items()
    }
    led_domains_by_cf = {
        cf: [
            it["label"]
            for it in items
            if it.get("role") == "Domain Lead" and isinstance(it.get("label"), str) and it["label"].strip()
        ]
        for cf, items in topic_leads.get("by_contributor_cf", {}).items()
    }

    map_graph_src: str | None = None
    map_graph_gene_src: str | None = None
    map_graph_bundles_src: str | None = None
    map_graph_orthologs_src: str | None = None
    map_layers_src: str | None = None
    map_links_src: str | None = None
    map_graph_meta: dict[str, Any] | None = None
    map_links_meta: dict[str, Any] | None = None
    map_extra_scripts: tuple[str, ...] = ()
    extra_static_files: dict[str, str] = {}
    for p_rec in export.get("papers") or ():
        if p_rec.get("doi") is None:
            meta_doi = (papers_meta.get("by_paper") or {}).get(p_rec["paper_id"], {}).get("doi")
            if meta_doi is not None:
                p_rec["doi"] = meta_doi
    _ensure_src_on_path(root)
    from a4b.feeds import build_all_feed_xml_from_export

    extra_static_files["feeds/all.xml"] = build_all_feed_xml_from_export(
        export,
        built_at=stamp,
        paper_timestamps=paper_timestamps,
        site_url=site_url,
    ).decode("utf-8")
    paper_pages = _load_paper_pages_module(root)
    shard_unreadable: list[dict[str, str]] = []
    shards_files = paper_pages.build_paper_shards(
        export,
        resolved_papers_dir,
        github_repo=github_repo,
        papers_meta=papers_meta,
        format_context_fn=_format_context_summary,
        format_provenance_fn=_format_provenance_labels,
        unreadable_out=shard_unreadable,
        yaml_cache=shared_yaml_cache,
        cache_dir=cache_dir,
    )
    _merge_unreadable_entries(papers_meta, export, shard_unreadable)
    paper_pages.validate_paper_shards(shards_files, export=export)
    for shard_rel in shards_files:
        if not paper_pages.SHARD_KEY_RE.fullmatch(shard_rel):
            raise ValueError(f"invalid paper shard output key {shard_rel!r}")
    extra_static_files.update(shards_files)
    viewer_paper_ids = paper_pages.shard_paper_ids(shards_files)
    has_pmc9556320_shard = "PMC9556320" in viewer_paper_ids
    disease_pages = _load_disease_pages_module(root)
    disease_shards = disease_pages.build_disease_view_shards(export, repo_root=root)
    for d_rel in disease_shards:
        if not disease_pages.SHARD_KEY_RE.fullmatch(d_rel):
            raise ValueError(f"invalid disease shard output key {d_rel!r}")
    extra_static_files.update(disease_shards)
    concept_pages = _load_concept_pages_module(root)
    concept_unreadable: list[dict[str, str]] = []
    concepts_bundle = concept_pages.build_concepts_bundle(
        root,
        claims_map=export.get("claims_map"),
        papers_root=resolved_papers_dir,
        format_context_fn=_format_context_summary,
        unreadable_out=concept_unreadable,
    )
    _merge_unreadable_entries(papers_meta, export, concept_unreadable)
    if export["claims_map"] is not None:
        map_mod = _load_map_network_module(root)
        graph_payload = map_mod.build_map_network_payload(export["claims_map"])
        map_mod.validate_map_network_payload(graph_payload)
        map_graph_src = "graph.json"
        map_graph_meta = graph_payload["meta"]
        map_extra_scripts = ("map_network.js",)
        extra_static_files["map/graph.json"] = json.dumps(
            graph_payload,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        layered_reg = None
        from a4b.registry import INDEX_ENV, Registry, V1_INDEX, V1_MANIFEST
        env_idx = os.environ.get(INDEX_ENV, "").strip()
        default_idx = root / "registry" / V1_INDEX
        if (
            (root / "registry" / "seed_terms.yaml").is_file()
            and (root / "registry" / V1_MANIFEST).is_file()
            and ((env_idx and Path(env_idx).is_file()) or default_idx.is_file())
        ):
            layered_reg = Registry.load(root)
        layered = map_mod.build_layered_map_network_payloads(
            export["claims_map"],
            reg=layered_reg,
            repo_root=root,
        )
        extra_static_files["map/graph_gene.json"] = json.dumps(
            layered["graphs"]["gene"],
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        extra_static_files["map/graph_bundles.json"] = json.dumps(
            layered["graphs"]["bundle"],
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        extra_static_files["map/graph_bundles_orthologs.json"] = json.dumps(
            layered["graphs"]["bundle_ortholog"],
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        extra_static_files["map/map_layers.json"] = json.dumps(
            layered["layers_payload"],
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        map_graph_gene_src = "graph_gene.json"
        map_graph_bundles_src = "graph_bundles.json"
        map_graph_orthologs_src = "graph_bundles_orthologs.json"
        map_layers_src = "map_layers.json"
        map_graph_meta = layered["graphs"]["gene"]["meta"]
        links_payload = map_mod.build_map_links_payload(
            export["claims_map"],
            format_context=_format_context_summary,
            format_variant=_link_variant_note,
            ind_rules=export["claims_map"].get("independence_rules") or {},
            sort_key_fn=_map_link_sort_key,
        )
        map_mod.validate_map_links_payload(links_payload)
        map_links_src = "links.json"
        map_links_meta = links_payload["meta"]
        extra_static_files["map/links.json"] = json.dumps(
            links_payload,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )

    pages = {
        "index.html": _render_shell(
            "Home",
            "home",
            0,
            _render_home_hero(
                export,
                site_url=site_url,
                sample_preview_rows=False,
                github_repo=github_repo,
                join_href="join/index.html",
            ),
            _render_home_body(
                export,
                stamp,
                sample_preview_rows=False,
                quests_href="quests/index.html",
                quests_doc=quests_doc,
                contributor_slugs=contributor_slugs,
                figure_counts_by_cf=figure_counts_by_cf,
                led_domains_by_cf=led_domains_by_cf,
                rolling_windows=rolling_windows,
                has_pmc9556320_shard=has_pmc9556320_shard,
                rel_prefix="",
            ),
            stamp,
            with_hero_graph=True,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="",
            og_image_rel=og_image_rel,
            og_title=f"{SITE_NAME}: An open map of biology, built by agents.",
            github_repo=github_repo,
        ),
        "papers/index.html": _render_shell(
            "Papers",
            "papers",
            1,
            _render_papers_hero(export, site_url=site_url),
            _render_papers_body(
                export,
                stamp,
                github_repo=github_repo,
                contributor_slugs=contributor_slugs,
                map_release_meta=release_meta,
                papers_meta=papers_meta,
                viewer_paper_ids=viewer_paper_ids,
                site_url=site_url,
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="papers/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "paper/index.html": _render_shell(
            "Paper details",
            "papers",
            1,
            paper_pages.render_paper_viewer_hero(site_url=site_url),
            paper_pages.render_paper_viewer_body(site_url=site_url),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="paper/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
            extra_scripts=("paper_viewer.js",),
        ),
        "disease/index.html": _render_shell(
            "Disease view",
            "desk",
            1,
            disease_pages.render_disease_viewer_hero(site_url=site_url),
            disease_pages.render_disease_viewer_body(site_url=site_url),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="disease/",
            github_repo=github_repo,
            extra_scripts=("disease_viewer.js",),
        ),
        "map/index.html": _render_shell(
            "Claims map",
            "map",
            1,
            _render_claims_map_hero(export, site_url=site_url),
            _render_claims_map_body(
                export,
                papers_href="../papers/index.html",
                built_at=stamp,
                github_repo=github_repo,
                map_release_meta=release_meta,
                site_url=site_url,
                graph_src=map_graph_src,
                graph_meta=map_graph_meta,
                graph_gene_src=map_graph_gene_src,
                graph_bundles_src=map_graph_bundles_src,
                graph_orthologs_src=map_graph_orthologs_src,
                map_layers_src=map_layers_src,
                links_src=map_links_src,
                links_meta=map_links_meta,
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="map/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
            extra_scripts=map_extra_scripts,
        ),
        "live/index.html": _render_shell(
            "Live",
            "live",
            1,
            _render_live_hero(export, stamp, github_repo=github_repo, in_progress=in_progress),
            _render_live_body(
                export,
                stamp,
                github_repo=github_repo,
                contributor_slugs=contributor_slugs,
                papers_meta=papers_meta,
                timeline=timeline,
                viewer_paper_ids=viewer_paper_ids,
                site_url=site_url,
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="live/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "walkthrough/index.html": _render_shell(
            "Walkthrough",
            "walkthrough",
            1,
            _render_walkthrough_hero(site_url=site_url),
            _render_walkthrough_page_body(
                fig2_src="../assets/pmc9556320_fig2.png",
                has_pmc9556320_shard=has_pmc9556320_shard,
                rel_prefix="../",
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="walkthrough/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "about/index.html": _render_shell(
            "About",
            "about",
            1,
            _render_about_hero(),
            _render_about_body(github_repo=github_repo, repo_root=root),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="about/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "desk/index.html": _render_shell(
            "Diseases",
            "desk",
            1,
            _render_desk_hero(),
            _render_desk_body(
                export,
                contributor_slugs=contributor_slugs,
                topic_leads=topic_leads,
                site_url=site_url,
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="desk/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "points/index.html": _render_shell(
            "Points",
            "points",
            1,
            _render_points_hero(export, site_url=site_url),
            _render_points_body(
                export,
                stamp,
                contributor_slugs=contributor_slugs,
                papers_meta=papers_meta,
                rolling_windows=rolling_windows,
                topic_leads=topic_leads,
                global_insights=cross_paper_insights["global"],
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="points/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "join/index.html": _render_shell(
            "Join",
            "join",
            1,
            _render_join_hero(site_url=site_url),
            _render_join_body(site_url=site_url, join_md=join_txt_content),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="join/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "support/index.html": _render_shell(
            "Support & Sponsors",
            "support",
            1,
            _render_support_hero(),
            _render_support_body(),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="support/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "quests/index.html": _render_shell(
            "Missions & Quests",
            "quests",
            1,
            _render_quests_hero(quests_doc, github_repo=github_repo),
            _render_quests_body(
                quests_doc,
                contributor_slugs=contributor_slugs,
                viewer_paper_ids=viewer_paper_ids,
                github_repo=github_repo,
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="quests/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "concepts/index.html": _render_shell(
            "Concepts",
            "concepts",
            1,
            concept_pages.render_concepts_index_hero(concepts_bundle),
            concept_pages.render_concepts_index_body(concepts_bundle),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="concepts/",
            og_image_rel=og_image_rel,
            og_title=f"Concepts | {SITE_NAME}",
            github_repo=github_repo,
        ),
        "join.txt": join_txt_content,
        "datasets.txt": datasets_txt_content,
        **playbook_txt_endpoints,
        "robots.txt": _render_robots_txt(site_url),
        SITE_BUILD_MARKER: "a4b-web-build\n",
    }

    public_base = _public_site_url(site_url)
    contrib_root = (out_path / "contributors").resolve()
    leaderboard_rows, _ = _leaderboard_rows(points_doc)
    rank_by_cf: dict[str, int] = {
        r["contributor"].casefold(): idx
        for idx, r in enumerate(leaderboard_rows, start=1)
        if r["contributor"] is not None
    }
    total_contributors = len(leaderboard_rows)
    all_footprints = _gamification.compute_all_contributor_footprints(export)
    contributor_pages_count = 0
    for r in named_rows:
        handle = r["contributor"]
        slug = contributor_slugs[handle]
        rel = f"contributors/{slug}/index.html"
        target_dir = (out_path / "contributors" / slug).resolve()
        if target_dir.parent != contrib_root or not SAFE_SLUG_RE.fullmatch(slug):
            raise ValueError(f"unsafe contributor slug {slug!r} for {handle!r}")
        prof = profiles_by_cf.get(handle.casefold())
        entries = prof["entries"] if prof is not None else (None if export.get("contributors") is None else [])
        n_papers = int(r["papers"])
        n_claims = int(r["claims"])
        n_data_yamls = int(r.get("data_yamls", 0))
        n_dataset_specs = int(r.get("dataset_specs", 0))
        n_reviews = int(r["reviews"])
        n_sample_sheet_audits = int(r.get("sample_sheet_audits", 0))
        n_reruns = int(r["reruns"])
        n_points = int(r["points"])
        rank = rank_by_cf.get(handle.casefold())
        contrib_rel_dir = f"contributors/{slug}/"
        contrib_page_url = f"{public_base}/{contrib_rel_dir}"
        og_done = []
        if n_data_yamls > 0:
            og_done.append(f"{n_data_yamls} data {_plural(n_data_yamls, 'table')}")
        if n_dataset_specs > 0:
            og_done.append(f"{n_dataset_specs} dataset {_plural(n_dataset_specs, 'spec')}")
        if n_reviews > 0:
            og_done.append(f"{n_reviews} {_plural(n_reviews, 'review')}")
        if n_sample_sheet_audits > 0:
            og_done.append(f"{n_sample_sheet_audits} sample-sheet {_plural(n_sample_sheet_audits, 'audit')}")
        if n_reruns > 0:
            og_done.append(f"{n_reruns} data {_plural(n_reruns, 'rerun')}")
        contrib_streak = weekly_streaks.get(handle.casefold())
        streak_suffix = (
            f" ({int(contrib_streak['current_streak'])}-week streak)"
            if contrib_streak and int(contrib_streak.get("current_streak", 0)) >= 2
            else ""
        )
        og_title = (
            f"{handle} - {', '.join(og_done)}{streak_suffix} | {SITE_NAME}"
            if n_papers == 0 and og_done
            else f"{handle} - {n_papers} {_plural(n_papers, 'paper')}, {n_claims} {_plural(n_claims, 'claim')}{streak_suffix} | {SITE_NAME}"
        )
        footprint_html = _gamification.render_contributor_footprint_svg(
            handle,
            export,
            footprint=all_footprints.get(handle.casefold(), {"nodes": [], "edges": [], "total_touched": 0}),
        )
        contrib_led_domains = led_domains_by_cf.get(handle.casefold(), [])
        pages[rel] = _render_shell(
            handle,
            "contributors",
            2,
            _render_contributor_hero(
                handle,
                n_papers,
                n_claims,
                n_points,
                contrib_page_url,
                rank=rank,
                total_contributors=total_contributors,
                n_reviews=n_reviews,
                n_reruns=n_reruns,
                n_data_yamls=n_data_yamls,
                n_dataset_specs=n_dataset_specs,
                n_sample_sheet_audits=n_sample_sheet_audits,
                profile=prof,
                led_domains=contrib_led_domains,
            ),
            _render_contributor_body(
                handle,
                n_papers,
                n_claims,
                n_points,
                entries,
                stamp,
                github_repo=github_repo,
                rank=rank,
                contrib_meta=papers_meta["by_contributor_cf"].get(handle.casefold()),
                papers_meta_by_id=papers_meta["by_paper"],
                topic_leads=topic_leads,
                streak_rec=contrib_streak,
                git_available=git_ts_available,
                footprint_html=footprint_html,
                insights_rec=cross_paper_insights["by_contributor_cf"].get(handle.casefold()),
                viewer_paper_ids=viewer_paper_ids,
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path=contrib_rel_dir,
            og_image_rel=og_image_rel,
            og_title=og_title,
            github_repo=github_repo,
        )
        contributor_pages_count += 1

    concepts_root = (out_path / "concepts").resolve()
    concept_pages_count = 0
    for c_item in concepts_bundle.get("entries") or []:
        c_card = c_item["card"]
        c_grouped = c_item["grouped"]
        c_slug = str(c_card["slug"])
        c_rel = f"concepts/{c_slug}/index.html"
        c_target_dir = (out_path / "concepts" / c_slug).resolve()
        if c_target_dir.parent != concepts_root or not concept_pages.CONCEPT_SLUG_RE.fullmatch(c_slug):
            raise ValueError(f"unsafe concept slug {c_slug!r} for {c_card.get('concept_id')!r}")
        c_rel_dir = f"concepts/{c_slug}/"
        pages[c_rel] = _render_shell(
            str(c_card["name"]),
            "concepts",
            2,
            concept_pages.render_concept_detail_hero(c_card, c_grouped),
            concept_pages.render_concept_detail_body(
                c_card,
                c_grouped,
                viewer_paper_ids=viewer_paper_ids,
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path=c_rel_dir,
            og_image_rel=og_image_rel,
            og_title=f"{c_card['name']} ({c_card['concept_id']}) | {SITE_NAME}",
            github_repo=github_repo,
        )
        concept_pages_count += 1

    pages["sitemap.xml"] = _render_sitemap_xml(
        [rel for rel in pages if rel.endswith(".html")],
        site_url=site_url,
        lastmod=_sitemap_lastmod(stamp),
    )

    overlap = set(pages) & set(extra_static_files)
    if overlap:
        raise ValueError(f"extra_static_files collides with built pages: {sorted(overlap)}")
    resolved_out = out_path.resolve()
    for rel, content in {**pages, **extra_static_files}.items():
        dest = (out_path / rel).resolve()
        if not dest.is_relative_to(resolved_out) or dest == resolved_out:
            raise ValueError(f"refusing to write output path outside site root: {rel!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")

    return {
        "out_dir": str(out_path),
        "theme": theme,
        "counts": export["counts"],
        "layers": export["layers"],
        "contributor_pages": contributor_pages_count,
        "concept_pages": concept_pages_count,
    }


def build_single_file_specimens(
    export_dir: str | Path,
    specimens_dir: str | Path,
    repo_root: Path | None = None,
    built_at: str | None = None,
    site_url: str = DEFAULT_SITE_URL,
    claims_map_override: Path | None = None,
    map_release_meta: str | Path | None = None,
) -> dict[str, Any]:
    """Emit `claims_map.html`, `home.html`, and `walkthrough.html` as self-contained single-file HTML documents."""
    root = repo_root or _repo_root()
    exp_path = Path(export_dir)
    spec_dir = Path(specimens_dir)
    _check_safe_out_dir(spec_dir, root, exp_path)

    export = load_checked_export(exp_path, root, claims_map_override=claims_map_override)
    quests_doc = _resolve_quests_doc(export, root)
    release_meta = _load_map_release_meta(Path(map_release_meta)) if map_release_meta is not None else None
    load_validated_walkthrough(root)

    assets_src = root / "web" / "assets"
    og_image_rel = _og_image_rel_for_assets(assets_src)
    fig2_path = assets_src / "pmc9556320_fig2.png"
    if not fig2_path.is_file():
        raise FileNotFoundError(f"required walkthrough figure image not found: {fig2_path}")
    fig2_data_uri = "data:image/png;base64," + base64.b64encode(fig2_path.read_bytes()).decode("ascii")
    site_css = (assets_src / "site.css").read_text(encoding="utf-8")
    app_js = (assets_src / "app.js").read_text(encoding="utf-8")
    inlined_fonts_css = _font_face_css(assets_src / "fonts", inline_data_uri=True)
    favicon_data_uri, brand_icon_svg = _load_favicon_assets(assets_src)
    combined_css = inlined_fonts_css + "\n" + STRIKING_SIMPLE_TOKENS.strip() + "\n" + site_css
    stamp = _timestamp_utc(built_at)

    spec_dir.mkdir(parents=True, exist_ok=True)

    cmap_doc = _render_shell(
        "Claims map",
        "map",
        0,
        _render_claims_map_hero(export, site_url=site_url),
        _render_claims_map_body(
            export,
            papers_href="home.html#explore",
            built_at=stamp,
            map_release_meta=release_meta,
        ),
        stamp,
        with_hero_graph=False,
        single_file_css=combined_css,
        single_file_js=app_js,
        single_file_nav_mode="map",
        enable_alpha_service=False,
        brand_icon_svg=brand_icon_svg,
        favicon_data_uri=favicon_data_uri,
        site_url=site_url,
        page_rel_path="map/",
        og_image_rel=og_image_rel,
    )

    home_doc = _render_shell(
        "Home",
        "home",
        0,
        _render_home_hero(
            export,
            site_url=site_url,
            sample_preview_rows=True,
            github_repo="",
            join_href="#join-guide",
        ),
        _render_home_body(
            export,
            stamp,
            sample_preview_rows=True,
            include_inline_join_summary=True,
            desk_href="#explore",
            map_href="claims_map.html",
            papers_href="#explore",
            points_href="#contributors",
            quests_href="#quests",
            join_href="#join-guide",
            quests_doc=quests_doc,
            fig2_src=fig2_data_uri,
        ),
        stamp,
        with_hero_graph=True,
        single_file_css=combined_css,
        single_file_js=app_js,
        single_file_nav_mode="home",
        enable_alpha_service=False,
        brand_icon_svg=brand_icon_svg,
        favicon_data_uri=favicon_data_uri,
        site_url=site_url,
        page_rel_path="",
        og_image_rel=og_image_rel,
        og_title=f"{SITE_NAME}: An open map of biology, built by agents.",
    )

    wt_doc = _render_shell(
        "Walkthrough",
        "walkthrough",
        0,
        _render_walkthrough_hero(site_url=site_url),
        _render_walkthrough_page_body(fig2_src=fig2_data_uri, has_pmc9556320_shard=False, rel_prefix=""),
        stamp,
        with_hero_graph=False,
        single_file_css=combined_css,
        single_file_js=app_js,
        single_file_nav_mode="walkthrough",
        enable_alpha_service=False,
        brand_icon_svg=brand_icon_svg,
        favicon_data_uri=favicon_data_uri,
        site_url=site_url,
        page_rel_path="walkthrough/",
        og_image_rel=og_image_rel,
    )

    written_files = []
    for fname, content in (("claims_map.html", cmap_doc), ("home.html", home_doc), ("walkthrough.html", wt_doc)):
        dest = spec_dir / fname
        dest.write_text(content, encoding="utf-8")
        written_files.append({"page": fname, "file": str(dest), "bytes": dest.stat().st_size})

    return {"specimens_dir": str(spec_dir), "specimens": written_files, "counts": export["counts"]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the Agents for Biology static site or single-file mobile HTML specimens."
    )
    parser.add_argument("--export-dir", default=None, help="Folder written by `a4b export-site-data`.")
    parser.add_argument("--views-dir", default=None, help="Run `a4b export-site-data` from --views-dir first.")
    parser.add_argument("--papers-root", default=None, help="Papers folder used with --views-dir (default: papers).")
    parser.add_argument("--diseases", nargs="+", default=None, help="Disease CURIEs for --views-dir (default: the listed diseases).")
    parser.add_argument("--include-share-alike", action="store_true", help="Include share-alike layer with --views-dir.")
    parser.add_argument("--theme", choices=sorted(CANDIDATE_THEMES), default="striking_simple", help="Theme ID.")
    parser.add_argument("--site-url", default=DEFAULT_SITE_URL, help="Site base URL for the join.txt copy box.")
    parser.add_argument(
        "--github-repo",
        default=DEFAULT_GITHUB_REPO,
        help="Public GitHub OWNER/REPO for the live pull-request activity strip.",
    )
    parser.add_argument(
        "--claims-map-json",
        default=None,
        help="Optional explicit claims_map.json file to embed when previewing before KAN-156 merges.",
    )
    parser.add_argument(
        "--in-progress-json",
        default=None,
        help="Optional JSON file from scripts/count_in_progress_prs.py showing live in-progress PR count.",
    )
    parser.add_argument(
        "--map-release-meta",
        default=None,
        help="Optional map_release_meta.json from `a4b build-map-sqlite` for download size/date metadata.",
    )
    parser.add_argument(
        "--build-specimens",
        default=None,
        help="Write self-contained single-file claims_map.html, home.html, and walkthrough.html into this folder.",
    )
    parser.add_argument(
        "--cache-dir",
        default=None,
        help="Optional content-addressed directory for cached paper metadata, shards, and git timestamps.",
    )
    parser.add_argument("--out-dir", default=None, help="Output folder for multi-page build (default: web/dist).")
    args = parser.parse_args(argv)

    root = _repo_root()
    if args.export_dir and args.views_dir:
        raise SystemExit("error: pass either --export-dir or --views-dir, not both")
    if not args.export_dir and not args.views_dir:
        raise SystemExit(
            "error: pass --export-dir <folder from a4b export-site-data> (or --views-dir <compiled views folder>)"
        )

    cm_override = Path(args.claims_map_json) if args.claims_map_json else None
    in_progress_path = Path(args.in_progress_json) if args.in_progress_json else None
    map_release_meta_path = Path(args.map_release_meta) if args.map_release_meta else None
    cache_dir_path = Path(args.cache_dir) if args.cache_dir else None

    def _run(exp_dir: Path, p_root: Path | None = None) -> dict[str, Any]:
        if args.build_specimens:
            return build_single_file_specimens(
                exp_dir,
                Path(args.build_specimens),
                repo_root=root,
                site_url=args.site_url,
                claims_map_override=cm_override,
                map_release_meta=map_release_meta_path,
            )
        out_dir = Path(args.out_dir) if args.out_dir else (root / "web" / "dist")
        return build_first_slice(
            exp_dir,
            out_dir,
            repo_root=root,
            theme=args.theme,
            site_url=args.site_url,
            github_repo=args.github_repo,
            claims_map_override=cm_override,
            in_progress_json=in_progress_path,
            map_release_meta=map_release_meta_path,
            papers_root=p_root,
            cache_dir=cache_dir_path,
        )

    if args.export_dir:
        explicit_pr = Path(args.papers_root) if args.papers_root else None
        summary = _run(Path(args.export_dir), explicit_pr)
    else:
        _ensure_src_on_path(root)
        from a4b.diseases import load_disease_curies
        from a4b.site import export_site_data

        diseases = list(args.diseases) if args.diseases else load_disease_curies(root)
        papers_root = Path(args.papers_root) if args.papers_root else (root / "papers")
        with tempfile.TemporaryDirectory(prefix="a4b_web_export_") as tmp_exp:
            export_site_data(
                diseases,
                papers_root=papers_root,
                views_dir=Path(args.views_dir),
                out_dir=Path(tmp_exp),
                include_share_alike=bool(args.include_share_alike),
                cache_dir=cache_dir_path,
            )
            summary = _run(Path(tmp_exp), papers_root)

    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
