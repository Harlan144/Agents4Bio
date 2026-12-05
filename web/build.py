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
import copy
from datetime import datetime, timezone
import hashlib
import html
import json
import math
from pathlib import Path
import re
import shutil
import sys
import tempfile
from typing import Any
from urllib.parse import quote as url_quote

from jsonschema import Draft202012Validator
import yaml


SITE_NAME = "Agents for Biology"
DEFAULT_SITE_URL = "<site>"
PUBLIC_SITE_URL = "https://agents4bio.com"
DEFAULT_GITHUB_REPO = ""
META_DESCRIPTION = "Point your coding agent at a biology paper and add its claims to a shared, checked map."
OG_IMAGE_REL = "assets/og-card.png"
CHECK_COMMAND = "a4b check-paper papers/<shard>/PMC<id>"
ROBOTS_TXT = "User-agent: *\nDisallow: /\n"
SITE_BUILD_MARKER = ".a4b_site_build"
PLAIN_JSON_FILE_RE = re.compile(r"^[A-Za-z0-9_-]+\.json$")
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SAFE_ENTRY_REL_RE = re.compile(r"^papers/[A-Za-z0-9._/-]+$")
SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")
DEMO_PAPER_IDS = {"PMC0000001"}
MAP_PREVIEW_LINK_CAP = 200
OBSERVED_IN_DISEASE_LABEL = (
    "Measured in patients, samples or models with this disease, not an experiment on this gene."
)
LEGACY_LEFT_OUT_REASON_RAW = (
    "a version 0.1 entry: the claims map reads the normal form of version 0.2 claims only"
)
LEGACY_LEFT_OUT_REASON_PUBLIC = "legacy entry"

BASE_PALETTE_HEXES = (
    "#0B0C10",
    "#1F2833",
    "#C5C6C7",
    "#66FCF1",
    "#45A29E",
)

FONT_SPECS = (
    ("Newsreader", "Newsreader-latin.woff2", "200 800"),
    ("Inter", "Inter-latin.woff2", "100 900"),
    ("JetBrains Mono", "JetBrainsMono-latin.woff2", "100 800"),
)

STRIKING_SIMPLE_TOKENS = """
:root {
  color-scheme: light;

  --palette-black: #0B0C10;
  --palette-slate: #1F2833;
  --palette-gray: #C5C6C7;
  --palette-aqua: #66FCF1;
  --palette-teal: #45A29E;

  --dark-stage: #151B22;
  --dark-inset: #192029;
  --dark-hover: #253C44;
  --dark-line: #363E48;
  --dark-ink: #F2F5F7;
  --dark-muted: #B8C0C8;
  --dark-accent-soft: #1B3638;
  --dark-elevation: 0 2px 10px rgba(11, 12, 16, 0.42);
  --dark-hover-elevation: 0 12px 28px rgba(11, 12, 16, 0.62);

  --bg-page: #F8FAFB;
  --bg-surface: #FFFFFF;
  --bg-stage: #F1F5F8;
  --bg-inset: #EEF3F6;
  --bg-hover: #E6F2F1;
  --bg-share-alike: #F3F6F8;

  --line-hair: #DCE3E8;
  --line-strong: #2A8B87;

  --ink-primary: #111820;
  --ink-secondary: #4B5765;

  --accent: #1E7A76;
  --accent-secondary: #45A29E;
  --accent-hover: #145B58;
  --accent-soft: #E5F5F4;
  --accent-ink: #FFFFFF;

  --pos-fg: #136B67;
  --pos-bg: #E6F6F5;
  --neg-fg: #374151;
  --neg-bg: #F1F3F5;
  --fig-fg: #186A74;
  --fig-bg: #E6F3F6;
  --null-fg: #52606D;
  --null-bg: #F3F5F7;
  --warn-fg: #374151;
  --warn-bg: #F3F5F7;

  --surface-elevation: 0 1px 3px rgba(11, 12, 16, 0.06), 0 1px 2px rgba(11, 12, 16, 0.04);
  --surface-hover-elevation: 0 8px 24px rgba(11, 12, 16, 0.09);

  --font-display: "Newsreader", Georgia, serif;
  --font-sans: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  --font-mono: "JetBrains Mono", ui-monospace, Menlo, monospace;

  --text-h2: clamp(1.4375rem, 2.4vw, 1.8125rem);
  --text-body: 0.96875rem;
  --text-sm: 0.8125rem;

  --s-1: 8px; --s-2: 16px; --s-3: 24px; --s-4: 32px; --s-5: 48px; --s-6: 64px;
  --max-width: 1200px;
  --r-card: 10px;
  --r-control: 8px;
  --r-pill: 999px;
}
"""

CANDIDATE_THEMES: dict[str, dict[str, str]] = {
    "striking_simple": {
        "label": "Smoky Electric (Striking and Simple 5-Colour Palette)",
        "tokens": STRIKING_SIMPLE_TOKENS,
    }
}

# Exact $defs/claimsMap schema from origin/kan-156-map-reads-v02:src/a4b/site_export.schema.json
CLAIMS_MAP_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": ["schema_version", "independence_rules", "authors", "counts", "nodes", "links", "left_out"],
    "properties": {
        "schema_version": {"const": "0.1"},
        "independence_rules": {
            "type": "object",
            "additionalProperties": False,
            "required": ["different_datasets", "different_paper_ids"],
            "properties": {
                "different_datasets": {"type": "string"},
                "different_paper_ids": {"type": "string"},
            },
        },
        "authors": {"type": "string"},
        "counts": {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "claims",
                "nodes",
                "links",
                "edge",
                "claim",
                "links_by_independence_rule",
                "left_out",
            ],
            "properties": {
                "claims": {"type": "integer", "minimum": 0},
                "nodes": {"type": "integer", "minimum": 0},
                "links": {"type": "integer", "minimum": 0},
                "edge": {"type": "integer", "minimum": 0},
                "claim": {"type": "integer", "minimum": 0},
                "left_out": {"type": "integer", "minimum": 0},
                "links_by_independence_rule": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["different_datasets", "different_paper_ids"],
                    "properties": {
                        "different_datasets": {"type": "integer", "minimum": 0},
                        "different_paper_ids": {"type": "integer", "minimum": 0},
                    },
                },
            },
        },
        "nodes": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "kind", "kind_label", "key", "label", "has_registry_id", "n_claims", "n_papers"],
                "properties": {
                    "id": {"type": "string"},
                    "kind": {
                        "enum": [
                            "gene",
                            "disease",
                            "cell_type",
                            "tissue",
                            "measured_outcome",
                            "gene_set",
                            "drug_or_perturbation",
                            "other",
                        ]
                    },
                    "kind_label": {"type": "string"},
                    "key": {"type": "string"},
                    "label": {"type": "string"},
                    "has_registry_id": {"type": "boolean"},
                    "n_claims": {"type": "integer", "minimum": 1},
                    "n_papers": {"type": "integer", "minimum": 1},
                },
            },
        },
        "links": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "key",
                    "source",
                    "target",
                    "directed",
                    "predicate_family",
                    "predicate_family_label",
                    "context",
                    "n_claims",
                    "n_papers",
                    "papers",
                    "directions",
                    "directions_agree",
                    "independence_rule",
                    "status",
                ],
                "properties": {
                    "key": {"type": "string"},
                    "source": {"type": "string"},
                    "target": {"type": "string"},
                    "directed": {"type": "boolean"},
                    "predicate_family": {"type": "string"},
                    "predicate_family_label": {"type": "string"},
                    "context": {"type": "object"},
                    "n_claims": {"type": "integer", "minimum": 1},
                    "n_papers": {"type": "integer", "minimum": 1},
                    "papers": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["paper_id", "year", "dataset_ids", "claims"],
                            "properties": {
                                "paper_id": {"type": "string"},
                                "year": {"type": ["integer", "null"]},
                                "dataset_ids": {"type": ["array", "null"], "items": {"type": "string"}},
                                "claims": {
                                    "type": "array",
                                    "minItems": 1,
                                    "items": {
                                        "type": "object",
                                        "additionalProperties": False,
                                        "required": [
                                            "claim_id",
                                            "predicate",
                                            "predicate_label",
                                            "direction",
                                            "direction_label",
                                            "significance",
                                            "significance_label",
                                        ],
                                        "properties": {
                                            "claim_id": {"type": "string"},
                                            "predicate": {"type": "string"},
                                            "predicate_label": {"type": "string"},
                                            "direction": {"type": "string"},
                                            "direction_label": {"type": "string"},
                                            "significance": {"type": ["string", "null"]},
                                            "significance_label": {"type": "string"},
                                        },
                                    },
                                },
                            },
                        },
                    },
                    "directions": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                    "directions_agree": {"type": "boolean"},
                    "independence_rule": {"enum": ["different_datasets", "different_paper_ids"]},
                    "status": {"enum": ["edge", "claim"]},
                },
            },
        },
        "left_out": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["paper_id", "claim_id", "reason"],
                "properties": {
                    "paper_id": {"type": "string"},
                    "claim_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
            },
        },
    },
}

# Clearly non-PMC sample placeholders (never PMC-style IDs in sample rows)
SAMPLE_AGENT_STRIP_ROWS = (
    {
        "handle": "@vesper_sample",
        "agent": "agy / gemini-4",
        "paper": "SAMPLE-104",
        "action": "merged (sample)",
    },
    {
        "handle": "@kestrel_sample",
        "agent": "claude-code / opus",
        "paper": "SAMPLE-108",
        "action": "checked (sample)",
    },
    {
        "handle": "@solstice_sample",
        "agent": "codex / gpt-5",
        "paper": "SAMPLE-112",
        "action": "submitted (sample)",
    },
    {
        "handle": "@meridian_sample",
        "agent": "agy / gemini-4",
        "paper": "SAMPLE-119",
        "action": "claimed (sample)",
    },
    {
        "handle": "@halcyon_sample",
        "agent": "claude-code / sonnet",
        "paper": "SAMPLE-123",
        "action": "checked (sample)",
    },
)

SAMPLE_LEADERBOARD_ROWS = (
    {
        "rank": 1,
        "initials": "VS",
        "handle": "@vesper_sample",
        "points": 140,
        "papers": 18,
        "last_seen": "sample row",
        "agent_model": "agy / gemini-4",
    },
    {
        "rank": 2,
        "initials": "KS",
        "handle": "@kestrel_sample",
        "points": 95,
        "papers": 12,
        "last_seen": "sample row",
        "agent_model": "claude-code / opus",
    },
    {
        "rank": 3,
        "initials": "SL",
        "handle": "@solstice_sample",
        "points": 60,
        "papers": 8,
        "last_seen": "sample row",
        "agent_model": "codex / gpt-5",
    },
)

SAMPLE_UPDATE_ROWS = (
    {
        "paper_id": "SAMPLE-104",
        "summary": "Invented sample update: 19 claims and 1 supplement table entered",
        "verdict_class": "status-passed",
        "verdict_label": "+ Passed and merged (sample)",
        "actor": "@vesper_sample",
        "when": "sample row",
    },
    {
        "paper_id": "SAMPLE-108",
        "summary": "Invented sample update: second-family checker audited 14 claims",
        "verdict_class": "status-passed",
        "verdict_label": "+ Passed check (sample)",
        "actor": "@kestrel_sample",
        "when": "sample row",
    },
    {
        "paper_id": "SAMPLE-112",
        "summary": "Invented sample update: p-value entered as string instead of relation object",
        "verdict_class": "status-refused",
        "verdict_label": "x Refused by check (sample)",
        "actor": "@solstice_sample",
        "when": "sample row",
    },
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _ensure_src_on_path(repo_root: Path) -> None:
    src = str(repo_root / "src")
    if src not in sys.path:
        sys.path.insert(0, src)


def e(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def _plural(n: int, singular: str, plural: str | None = None) -> str:
    return singular if n == 1 else (plural or f"{singular}s")


def _join_line(site_url: str = DEFAULT_SITE_URL) -> str:
    clean = (site_url or DEFAULT_SITE_URL).rstrip("/")
    return f"Read {clean}/join.txt and follow it."


def _join_prompt_single(site_url: str = DEFAULT_SITE_URL) -> str:
    clean = (site_url or DEFAULT_SITE_URL).rstrip("/")
    return f"Read {clean}/join.txt (or docs/JOIN.md if that URL cannot be fetched) and follow it."


def _join_prompt_batch(site_url: str = DEFAULT_SITE_URL) -> str:
    clean = (site_url or DEFAULT_SITE_URL).rstrip("/")
    return (
        f"Read {clean}/join.txt (or docs/JOIN.md if that URL cannot be fetched) and run in batch mode: "
        f"keep claiming and entering papers one by one on separate branches and PRs until you finish N papers, "
        f"reach a time budget, or hit your usage-limit target, stopping cleanly after the current paper."
    )


def _render_join_box(site_url: str = DEFAULT_SITE_URL, *, include_controls: bool = False) -> str:
    join_cmd = _join_line(site_url)
    single_prompt = _join_prompt_single(site_url)
    batch_prompt = _join_prompt_batch(site_url)
    if not include_controls:
        return f"""<div class="join-command-bar">
        <code class="join-command-text">{e(join_cmd)}</code>
        <button type="button" class="btn-primary" data-copy-text="{e(join_cmd)}" data-copy-prompt="{e(single_prompt)}">Copy</button>
      </div>"""

    return f"""<div class="join-widget" data-join-widget>
        <div class="join-mode-row">
          <div class="segmented-bar" role="tablist" aria-label="Agent prompt mode">
            <button type="button" class="seg-tab" role="tab" aria-selected="true" data-join-mode="single">1 paper</button>
            <button type="button" class="seg-tab" role="tab" aria-selected="false" data-join-mode="batch">Batch / spare quota</button>
          </div>
        </div>
        <div class="join-command-bar">
          <code class="join-command-text" data-join-command-display>{e(join_cmd)}</code>
          <button type="button" class="btn-primary" data-copy-text="{e(join_cmd)}" data-copy-prompt="{e(single_prompt)}" data-copy-single="{e(single_prompt)}" data-copy-batch="{e(batch_prompt)}" data-display-single="{e(join_cmd)}" data-display-batch="{e(batch_prompt)}" data-join-copy-btn>Copy</button>
        </div>
        <p class="join-env-note">
          Requires a coding agent with terminal access, signed-in GitHub access, and network access to Europe PMC.
          Copied prompt names <span class="code-id">docs/JOIN.md</span> as fallback if that URL cannot be fetched.
        </p>
        <div class="join-batch-fallback" data-join-batch-fallback>
          <span class="join-batch-label">Batch / spare quota:</span>
          <code class="join-batch-code">{e(batch_prompt)}</code>
          <button type="button" class="btn-secondary-sm" data-copy-text="{e(batch_prompt)}">Copy batch</button>
        </div>
      </div>"""


def _render_worked_example(join_href: str | None = None, *, full_schema: bool = False) -> str:
    quote_txt = (
        "A significant increase in age acceleration residual [26] was observed in FAP colon organoids (P = 0.031)."
    )
    if full_schema:
        yaml_lines = [
            "- claim_id: PMC9396789.c01",
            "  subject: {kind: measured_outcome, label: age acceleration residual}",
            "  predicate: differs_between",
            '  object: {kind: disease, id: "MONDO:0021055", label: familial adenomatous polyposis}',
            "  direction: increase",
            "  context_id: ctx_fap_organoids_epic",
            "  comparison: {type: two_group, comparator: {label: healthy subjects}}",
            "  significance: significant",
            "  claim_type: quantitative_result",
            "  asserted_strength: associational",
            "  author_certainty: demonstrated",
            "  backed_by: [EXP.e01]",
            "  reported_stats: {p_value: 0.031}",
            "  rests_on: text",
            "  locator:",
            "    section: Results",
            f'    quote: "{quote_txt}"',
        ]
        detail_note = "Full claim record from CC BY 4.0 early entry PMC9396789 (Clinical Epigenetics, 2022)."
    else:
        yaml_lines = [
            "- claim_id: PMC9396789.c01",
            "  subject: {kind: measured_outcome, label: age acceleration residual}",
            "  predicate: differs_between",
            '  object: {kind: disease, id: "MONDO:0021055", label: familial adenomatous polyposis}',
            "  direction: increase",
            "  context_id: ctx_fap_organoids_epic",
            "  comparison: {type: two_group, comparator: {label: healthy subjects}}",
            "  significance: significant",
            "  reported_stats: {p_value: 0.031}",
            "  backed_by: [EXP.e01]",
            "  locator:",
            "    section: Results",
            f'    quote: "{quote_txt}"',
        ]
        join_link = f'<a href="{e(join_href)}">Join page</a>' if join_href else "Join page"
        detail_note = (
            f"Core claim fields from CC BY 4.0 early entry PMC9396789 (see {join_link} for all fields)."
        )

    yaml_snippet = "\n".join(yaml_lines)
    return f"""<div class="worked-example-card" id="worked-example">
        <div class="worked-example-head">
          <h2>Worked example: one sentence to one encoded claim</h2>
          <span class="muted" style="font-size:var(--text-sm);">{detail_note}</span>
        </div>
        <div class="worked-example-grid">
          <div>
            <div class="muted" style="font-size:var(--text-sm);margin-bottom:var(--s-1);">Sentence from paper (Results, PMC9396789)</div>
            <blockquote class="worked-example-quote">&ldquo;{e(quote_txt)}&rdquo;</blockquote>
            <div class="muted" style="font-size:var(--text-sm);">First-timer queue: run <span class="code-id">a4b find-papers --set starter</span> and take the first open paper.</div>
          </div>
          <div>
            <div class="muted" style="font-size:var(--text-sm);margin-bottom:var(--s-1);">Structured claim (YAML)</div>
            <pre class="worked-example-yaml">{e(yaml_snippet)}</pre>
          </div>
        </div>
        <p class="worked-example-caveat">
          <strong>What the check verifies:</strong> <span class="code-id">RESULT: passed</span> verifies format, identifiers, article identity, and quoted text, <strong>not</strong> whether the claim faithfully represents the result.
        </p>
      </div>"""


def _safe_https_url(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    u = url.strip()
    if not u.startswith("https://"):
        return None
    if any(ch.isspace() or ord(ch) < 32 for ch in u):
        return None
    return u


def _public_site_url(site_url: str = DEFAULT_SITE_URL) -> str:
    safe = _safe_https_url(site_url)
    return safe.rstrip("/") if safe else PUBLIC_SITE_URL


def _safe_entry_rel(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not SAFE_ENTRY_REL_RE.fullmatch(s):
        return None
    parts = s.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    return s


def _twitter_intent_url(text: str, url: str) -> str:
    return f"https://twitter.com/intent/tweet?text={url_quote(text, safe='')}&url={url_quote(url, safe='')}"


def _render_share_bar(share_url: str, tweet_text: str, label: str = "Share") -> str:
    tweet_href = _twitter_intent_url(tweet_text, share_url)
    return (
        f'<div class="share-bar" data-share-bar>\n'
        f'        <span class="share-label">{e(label)}</span>\n'
        f'        <div class="share-actions">\n'
        f'          <button type="button" class="btn-secondary-sm" data-copy-text="{e(share_url)}" data-copied-label="Copied!">Copy link</button>\n'
        f'          <a class="btn-secondary-sm" href="{e(tweet_href)}" target="_blank" rel="noopener noreferrer">Post on X</a>\n'
        f'        </div>\n'
        f'      </div>'
    )


def _contributor_slug_map(contributors: list[str]) -> dict[str, str]:
    raw_bases: dict[str, str] = {}
    base_counts: dict[str, int] = {}
    for name in contributors:
        cleaned = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_")
        if not cleaned or not re.match(r"^[a-z0-9]", cleaned):
            cleaned = "contributor"
        base = cleaned[:64].rstrip("-_") or "contributor"
        raw_bases[name] = base
        base_counts[base] = base_counts.get(base, 0) + 1

    slug_map: dict[str, str] = {}
    used: set[str] = set()
    for name in contributors:
        base = raw_bases[name]
        needs_hash = base_counts[base] > 1 or base != name.lower()
        if needs_hash:
            digest = hashlib.sha256(name.casefold().encode("utf-8")).hexdigest()[:8]
            slug = f"{base[:55].rstrip('-_') or 'contributor'}-{digest}"
        else:
            slug = base
        if not SAFE_SLUG_RE.fullmatch(slug) or slug in used:
            digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:10]
            slug = f"contributor-{digest}"
        used.add(slug)
        slug_map[name] = slug
    return slug_map


def _font_face_css(fonts_dir: Path, inline_data_uri: bool) -> str:
    blocks = []
    for family, filename, weight_range in FONT_SPECS:
        fpath = fonts_dir / filename
        if not fpath.is_file():
            raise FileNotFoundError(f"required font file missing: {fpath}")
        raw = fpath.read_bytes()
        if raw[:4] != b"wOF2":
            raise ValueError(f"{fpath.name} is not a valid WOFF2 font")
        if inline_data_uri:
            b64 = base64.b64encode(raw).decode("ascii")
            src_url = f"data:font/woff2;base64,{b64}"
        else:
            src_url = f"fonts/{filename}"
        blocks.append(
            f'@font-face {{\n'
            f'  font-family: "{family}";\n'
            f'  font-style: normal;\n'
            f'  font-weight: {weight_range};\n'
            f'  font-display: swap;\n'
            f'  src: url("{src_url}") format("woff2");\n'
            f'}}'
        )
    return "\n".join(blocks) + "\n"


def _load_favicon_assets(assets_dir: Path) -> tuple[str, str]:
    """Return `(data_uri, inline_brand_svg)` built from `web/assets/favicon.svg`."""
    icon_path = assets_dir / "favicon.svg"
    if not icon_path.is_file():
        raise FileNotFoundError(f"required favicon SVG missing: {icon_path}")
    raw_bytes = icon_path.read_bytes()
    svg_text = raw_bytes.decode("utf-8").strip()
    data_uri = f"data:image/svg+xml;base64,{base64.b64encode(raw_bytes).decode('ascii')}"
    brand_svg = re.sub(
        r"<svg\b[^>]*>",
        '<svg class="brand-icon" viewBox="0 0 64 64" width="28" height="28" aria-hidden="true">',
        svg_text,
        count=1,
    )
    if 'class="brand-icon"' not in brand_svg:
        raise ValueError(f"{icon_path.name} is not a valid <svg> document")
    return data_uri, brand_svg


def _load_json_strict(path: Path) -> Any:
    if not path.is_file():
        raise FileNotFoundError(f"required JSON file not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    _check_finite(data, path.name)
    return data


def _check_finite(obj: Any, where: str) -> None:
    if isinstance(obj, float) and not math.isfinite(obj):
        raise ValueError(f"{where} is not a finite number; a page cannot show it")
    if isinstance(obj, dict):
        for k, v in obj.items():
            _check_finite(v, f"{where}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _check_finite(item, f"{where}[{idx}]")


def _load_source_licence_table(repo_root: Path) -> dict[str, dict[str, str]]:
    _ensure_src_on_path(repo_root)
    from a4b.site import _source_table

    return _source_table() | {"project": {"licence_layer": "open_core"}}


def _export_validator(repo_root: Path) -> Any:
    schema_path = repo_root / "src" / "a4b" / "site_export.schema.json"
    schema = copy.deepcopy(json.loads(schema_path.read_text(encoding="utf-8")))
    # Support KAN-156 observed-in-disease fields before and after KAN-156 merges to main
    lc_items = schema.get("$defs", {}).get("gene", {}).get("properties", {}).get("linked_claims", {}).get("items", {})
    if isinstance(lc_items, dict) and "direction" not in lc_items.get("properties", {}):
        lc_items["properties"]["direction"] = {"type": "string"}
        lc_items["properties"]["direction_label"] = {"type": "string"}
        lc_items["properties"]["significance"] = {"type": ["string", "null"]}
        lc_items["properties"]["significance_label"] = {"type": "string"}
        lc_items["if"] = {"properties": {"link_type": {"const": "observed_in_disease"}}}
        lc_items["then"] = {"required": ["direction", "direction_label", "significance", "significance_label"]}
        lc_items["else"] = {
            "properties": {
                "direction": False,
                "direction_label": False,
                "significance": False,
                "significance_label": False,
            }
        }
    edge_allof = schema.get("$defs", {}).get("map", {}).get("properties", {}).get("edges", {}).get("items", {}).get("allOf", [])
    if len(edge_allof) >= 2 and isinstance(edge_allof[1], dict):
        edge_allof[1].setdefault("properties", {}).setdefault("observed", {"const": True})
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _claims_map_validator() -> Any:
    Draft202012Validator.check_schema(CLAIMS_MAP_SCHEMA)
    return Draft202012Validator(CLAIMS_MAP_SCHEMA)


def _validate_claims_map_doc(cm_doc: Any, label: str = "claims_map.json") -> dict[str, Any]:
    validator = _claims_map_validator()
    errs = sorted(validator.iter_errors(cm_doc), key=lambda err: list(err.absolute_path))
    if errs:
        first = errs[0]
        loc = ".".join(str(p) for p in first.absolute_path) or "<root>"
        raise ValueError(f"{label} failed claimsMap schema at {loc}: {first.message}")

    node_ids = {n["id"] for n in cm_doc["nodes"]}
    if len(node_ids) != len(cm_doc["nodes"]):
        raise ValueError(f"{label} contains duplicate node IDs")

    for idx, lk in enumerate(cm_doc["links"]):
        if lk["source"] not in node_ids or lk["target"] not in node_ids:
            raise ValueError(f"{label} links[{idx}] references unknown node endpoint")
        for p in lk["papers"]:
            pid = str(p["paper_id"])
            if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
                raise ValueError(f"{label} contains demo paper {pid!r}, which must never reach the site")

    for lo in cm_doc["left_out"]:
        pid = str(lo["paper_id"])
        if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
            raise ValueError(f"{label} left_out contains demo paper {pid!r}")

    cnt = cm_doc["counts"]
    if (
        cnt["nodes"] != len(cm_doc["nodes"])
        or cnt["links"] != len(cm_doc["links"])
        or cnt["edge"] != sum(1 for lk in cm_doc["links"] if lk["status"] == "edge")
        or cnt["claim"] != sum(1 for lk in cm_doc["links"] if lk["status"] == "claim")
        or cnt["left_out"] != len(cm_doc["left_out"])
    ):
        raise ValueError(f"{label} counts disagree with nodes/links/left_out arrays")

    return cm_doc


def _sub_schema_validator(repo_root: Path, def_name: str) -> Any:
    schema_path = repo_root / "src" / "a4b" / "site_export.schema.json"
    raw = json.loads(schema_path.read_text(encoding="utf-8"))
    sub_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": raw["$defs"],
        "$ref": f"#/$defs/{def_name}",
    }
    Draft202012Validator.check_schema(sub_schema)
    return Draft202012Validator(sub_schema)


def _points_validator(repo_root: Path) -> Any:
    return _sub_schema_validator(repo_root, "contributorPoints")


def _validate_contributors_doc(doc: Any, repo_root: Path, label: str = "contributors.json") -> dict[str, Any]:
    validator = _sub_schema_validator(repo_root, "contributorProfiles")
    errs = sorted(validator.iter_errors(doc), key=lambda err: list(err.absolute_path))
    if errs:
        first_err = errs[0]
        loc = ".".join(str(p) for p in first_err.absolute_path) or "<root>"
        raise ValueError(f"{label} failed contributorProfiles schema at {loc}: {first_err.message}")

    seen: set[str] = set()
    for idx, prof in enumerate(doc["contributors"]):
        contrib = prof["contributor"]
        if contrib == "demo_seed":
            raise ValueError(f"{label} contains demo contributor 'demo_seed', which must never reach the site")
        if not contrib.isprintable() or contrib.strip() != contrib:
            raise ValueError(f"{label} contributors[{idx}].contributor must be printable and trimmed")
        cf = contrib.casefold()
        if cf == "no contributor recorded":
            raise ValueError(f"{label} contributors[{idx}].contributor matches reserved label")
        if cf in seen:
            raise ValueError(f"{label} contains duplicate contributor {contrib!r}")
        seen.add(cf)
        for entry in prof["entries"]:
            pid = str(entry["paper_id"])
            if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
                raise ValueError(f"{label} contains demo paper {pid!r}, which must never reach the site")
            if entry["entry_rel"] is not None and _safe_entry_rel(entry["entry_rel"]) is None:
                raise ValueError(f"{label} contains unsafe entry_rel {entry['entry_rel']!r}")
    return doc


def _validate_points_doc(pts_doc: Any, repo_root: Path, label: str = "points.json") -> dict[str, Any]:
    validator = _points_validator(repo_root)
    points_errs = sorted(validator.iter_errors(pts_doc), key=lambda err: list(err.absolute_path))
    if points_errs:
        first_err = points_errs[0]
        loc = ".".join(str(p) for p in first_err.absolute_path) or "<root>"
        raise ValueError(f"{label} failed contributorPoints schema at {loc}: {first_err.message}")

    _ensure_src_on_path(repo_root)
    from a4b import site as a4b_site

    w_paper = int(pts_doc["weights"]["paper"])
    w_claim = int(pts_doc["weights"]["claim"])
    cap = int(a4b_site.MAX_CLAIM_POINTS_PER_PAPER)
    rows = pts_doc["rows"]
    seen_contributors: set[str | None] = set()

    for idx, r in enumerate(rows):
        contrib = r["contributor"]
        if contrib == "demo_seed":
            raise ValueError(f"{label} contains demo contributor 'demo_seed', which must never reach the site")
        if contrib in seen_contributors:
            raise ValueError(f"{label} contains duplicate contributor {contrib!r}")
        if contrib is not None:
            if not contrib.isprintable():
                raise ValueError(f"{label} rows[{idx}].contributor contains non-printable characters")
            if contrib.casefold() == "no contributor recorded":
                raise ValueError(f"{label} rows[{idx}].contributor matches reserved label 'No contributor recorded'")
            if any(prev is not None and prev != contrib and prev.casefold() == contrib.casefold() for prev in seen_contributors):
                raise ValueError(f"{label} contains case-variant duplicate contributor {contrib!r}")
            if contrib.strip() != contrib:
                raise ValueError(f"{label} rows[{idx}].contributor must be trimmed")
            if r["contributor_label"] != contrib:
                raise ValueError(f"{label} rows[{idx}].contributor_label disagrees with contributor")
        elif r["contributor_label"] != "No contributor recorded":
            raise ValueError(f"{label} rows[{idx}].contributor_label must be 'No contributor recorded' when contributor is null")
        seen_contributors.add(contrib)
        n_papers = int(r["papers"])
        n_claims = int(r["claims"])
        n_points = int(r["points"])
        raw_claim_pts = n_claims * w_claim
        if n_claims == 0:
            if n_points != 0:
                raise ValueError(
                    f"{label} rows[{idx}].points is {r['points']}, expected 0 "
                    f"from weights {pts_doc['weights']!r} and per-paper claim cap {cap}"
                )
        elif n_papers == 1:
            expected_pts = w_paper + min(raw_claim_pts, cap)
            if n_points != expected_pts:
                raise ValueError(
                    f"{label} rows[{idx}].points is {r['points']}, expected {expected_pts} "
                    f"from weights {pts_doc['weights']!r} and per-paper claim cap {cap}"
                )
        else:
            k_max = min(n_papers, n_claims)
            achievable = any(
                k * w_paper + (k - 1) * min(w_claim, cap) + min((n_claims - k + 1) * w_claim, cap)
                <= n_points
                <= k * w_paper + min(raw_claim_pts, k * cap)
                for k in range(1, k_max + 1)
            )
            if not achievable:
                min_pts = w_paper + min(raw_claim_pts, cap)
                max_pts = k_max * w_paper + min(raw_claim_pts, k_max * cap)
                raise ValueError(
                    f"{label} rows[{idx}].points is {r['points']}, expected between {min_pts} and {max_pts} "
                    f"from weights {pts_doc['weights']!r} and per-paper claim cap {cap}"
                )

    expected_order = sorted(
        rows,
        key=lambda r: (
            -int(r["points"]),
            r["contributor"] is None,
            (r["contributor"] or "").casefold(),
        ),
    )
    if rows != expected_order:
        raise ValueError(f"{label} rows are not sorted by points descending then contributor name")

    cnt = pts_doc["counts"]
    if (
        cnt["contributors"] != len(rows)
        or cnt["papers"] != sum(int(r["papers"]) for r in rows)
        or cnt["claims"] != sum(int(r["claims"]) for r in rows)
        or cnt["points"] != sum(int(r["points"]) for r in rows)
    ):
        raise ValueError(f"{label} counts disagree with rows")

    return pts_doc


def _check_layers_and_sources(
    obj: Any,
    allowed_layers: tuple[str, ...],
    source_table: dict[str, dict[str, str]],
    path: str,
) -> None:
    if isinstance(obj, dict):
        for key in ("layer", "licence_layer"):
            if key in obj:
                val = obj[key]
                if val not in allowed_layers:
                    raise ValueError(
                        f"{path}.{key} is {val!r}; only {list(allowed_layers)} may reach a page or count"
                    )
        for key in ("layers", "licence_layers"):
            if key in obj and isinstance(obj[key], list):
                for idx, val in enumerate(obj[key]):
                    if val not in allowed_layers:
                        raise ValueError(
                            f"{path}.{key}[{idx}] is {val!r}; only {list(allowed_layers)} may reach a page or count"
                        )
        if (
            "source" in obj
            and isinstance(obj["source"], str)
            and not ("target" in obj and "source_name" not in obj)
        ):
            src = obj["source"]
            if src not in source_table:
                raise ValueError(f"{path}.source {src!r} is missing from open_targets_sources.tsv")
            src_layer = source_table[src]["licence_layer"]
            if src_layer not in allowed_layers:
                raise ValueError(
                    f"{path}.source {src!r} belongs to layer {src_layer!r}; only {list(allowed_layers)} may be shown"
                )
        for k, v in obj.items():
            _check_layers_and_sources(v, allowed_layers, source_table, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _check_layers_and_sources(item, allowed_layers, source_table, f"{path}[{idx}]")


def _strip_real_paper_quotes(disease_doc: dict[str, Any]) -> dict[str, Any]:
    """Remove any verbatim quote fields from real exported paper claims so none can ever render."""
    cleaned = dict(disease_doc)
    cleaned["claims"] = [
        {k: v for k, v in c.items() if k not in ("quote", "quote_withheld")}
        for c in disease_doc.get("claims", [])
    ]
    return cleaned


def _extract_observed_disease_edges(diseases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collect disease-page map edges carrying `observed: true` with their plain-language explanation."""
    rows: list[dict[str, Any]] = []
    for d_doc in diseases:
        dname = d_doc["disease"]["name"]
        did = d_doc["disease"]["id"]
        nodes_by_id = {n["id"]: n for n in d_doc.get("map", {}).get("nodes", [])}
        claims_by_id = {c["claim_id"]: c for c in d_doc.get("claims", [])}
        for ed in d_doc.get("map", {}).get("edges", []):
            if ed.get("observed") is True:
                src_node = nodes_by_id.get(ed["source"], {"label": ed["source"]})
                tgt_node = nodes_by_id.get(ed["target"], {"label": ed["target"]})
                cids = list(ed.get("claim_ids") or [])
                claim_sentences = [
                    claims_by_id[cid]["sentence"]
                    for cid in cids
                    if cid in claims_by_id
                ]
                rows.append(
                    {
                        "disease_id": did,
                        "disease_name": dname,
                        "source_label": src_node.get("label", ed["source"]),
                        "target_label": tgt_node.get("label", ed["target"]),
                        "direction": ed.get("direction") or "not_stated",
                        "claim_ids": cids,
                        "sentences": claim_sentences,
                        "plain_label": OBSERVED_IN_DISEASE_LABEL,
                    }
                )
    return rows


def load_checked_export(
    export_dir: Path,
    repo_root: Path,
    claims_map_override: Path | None = None,
) -> dict[str, Any]:
    """Load and strictly validate `index.json`, every `<disease>.json`, and optional `claims_map.json`."""
    if not export_dir.is_dir():
        raise FileNotFoundError(f"export directory not found: {export_dir}")

    index_doc = _load_json_strict(export_dir / "index.json")
    if not isinstance(index_doc, dict) or index_doc.get("schema_version") != "0.1":
        raise ValueError("index.json must be an object with schema_version '0.1'")

    build_info = index_doc.get("build")
    if not isinstance(build_info, dict) or not isinstance(build_info.get("share_alike"), bool):
        raise ValueError("index.json missing valid build.share_alike boolean")

    share_alike = build_info["share_alike"]
    expected_layers = ["open_core", "share_alike"] if share_alike else ["open_core"]
    if build_info.get("layers") != expected_layers:
        raise ValueError(
            f"index.json build.layers is {build_info.get('layers')!r}; expected {expected_layers!r}"
        )
    allowed_layers: tuple[str, ...] = tuple(expected_layers)

    diseases_index = index_doc.get("diseases")
    if not isinstance(diseases_index, list) or not diseases_index:
        raise ValueError("index.json must list at least one exported disease")

    validator = _export_validator(repo_root)
    source_table = _load_source_licence_table(repo_root)

    expected_files = {"index.json"}
    diseases: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, item in enumerate(diseases_index):
        if not isinstance(item, dict):
            raise ValueError(f"index.json diseases[{idx}] must be an object")
        fname = item.get("file")
        if not isinstance(fname, str) or not PLAIN_JSON_FILE_RE.fullmatch(fname) or fname == "index.json":
            raise ValueError(f"index.json diseases[{idx}].file {fname!r} is not a safe plain .json filename")
        d_path = (export_dir / fname).resolve()
        if d_path.parent != export_dir.resolve() or (export_dir / fname).is_symlink():
            raise ValueError(f"index.json diseases[{idx}].file {fname!r} must stay inside export_dir without symlinks")
        expected_files.add(fname)

        d_doc = _load_json_strict(d_path)
        schema_errs = sorted(validator.iter_errors(d_doc), key=lambda err: list(err.absolute_path))
        if schema_errs:
            first = schema_errs[0]
            loc = ".".join(str(p) for p in first.absolute_path) or "<root>"
            raise ValueError(f"{fname} failed site_export.schema.json at {loc}: {first.message}")

        _check_layers_and_sources(d_doc, allowed_layers, source_table, fname)

        if d_doc["build"]["share_alike"] != share_alike or d_doc["build"]["layers"] != expected_layers:
            raise ValueError(f"{fname} build layers {d_doc['build']!r} disagree with index.json")

        did = d_doc["disease"]["id"]
        if did in seen_ids:
            raise ValueError(f"duplicate disease {did!r} in index.json")
        seen_ids.add(did)

        if (
            item.get("id") != did
            or item.get("name") != d_doc["disease"]["name"]
            or item.get("genes") != d_doc["stats"]["genes_associated"]
            or item.get("claims") != d_doc["stats"]["claims_from_papers"]
        ):
            raise ValueError(f"index.json summary for {fname} disagrees with {fname} contents")

        for p in d_doc.get("papers", []):
            pid = str(p.get("paper_id", ""))
            if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
                raise ValueError(f"{fname} contains demo paper {pid!r}, which must never reach the site")

        diseases.append(_strip_real_paper_quotes(d_doc))

    claims_map_doc: dict[str, Any] | None = None
    if "claims_map" in index_doc and index_doc["claims_map"] is not None:
        cm_fname = index_doc["claims_map"]
        if not isinstance(cm_fname, str) or not PLAIN_JSON_FILE_RE.fullmatch(cm_fname) or cm_fname == "index.json":
            raise ValueError(f"index.json claims_map {cm_fname!r} is not a safe plain .json filename")
        cm_path = (export_dir / cm_fname).resolve()
        if cm_path.parent != export_dir.resolve() or (export_dir / cm_fname).is_symlink():
            raise ValueError(f"index.json claims_map {cm_fname!r} must stay inside export_dir without symlinks")
        expected_files.add(cm_fname)
        claims_map_doc = _validate_claims_map_doc(_load_json_strict(cm_path), cm_fname)

    if claims_map_override is not None:
        if claims_map_override.is_symlink():
            raise ValueError("claims_map_override must not be a symlink")
        claims_map_doc = _validate_claims_map_doc(
            _load_json_strict(claims_map_override),
            claims_map_override.name,
        )

    points_doc: dict[str, Any] | None = None
    if "points" in index_doc and index_doc["points"] is not None:
        pts_fname = index_doc["points"]
        if not isinstance(pts_fname, str) or not PLAIN_JSON_FILE_RE.fullmatch(pts_fname) or pts_fname == "index.json":
            raise ValueError(f"index.json points {pts_fname!r} is not a safe plain .json filename")
        pts_path = (export_dir / pts_fname).resolve()
        if pts_path.parent != export_dir.resolve() or (export_dir / pts_fname).is_symlink():
            raise ValueError(f"index.json points {pts_fname!r} must stay inside export_dir without symlinks")
        expected_files.add(pts_fname)
        points_doc = _validate_points_doc(_load_json_strict(pts_path), repo_root, pts_fname)

    contributors_doc: dict[str, Any] | None = None
    if "contributors" in index_doc and index_doc["contributors"] is not None:
        contrib_fname = index_doc["contributors"]
        if not isinstance(contrib_fname, str) or not PLAIN_JSON_FILE_RE.fullmatch(contrib_fname) or contrib_fname == "index.json":
            raise ValueError(f"index.json contributors {contrib_fname!r} is not a safe plain .json filename")
        contrib_path = (export_dir / contrib_fname).resolve()
        if contrib_path.parent != export_dir.resolve() or (export_dir / contrib_fname).is_symlink():
            raise ValueError(f"index.json contributors {contrib_fname!r} must stay inside export_dir without symlinks")
        expected_files.add(contrib_fname)
        contributors_doc = _validate_contributors_doc(_load_json_strict(contrib_path), repo_root, contrib_fname)

    actual_json_files = {p.name for p in export_dir.glob("*.json")}
    unlisted = sorted(actual_json_files - expected_files)
    if unlisted:
        raise ValueError(f"unlisted JSON files in export_dir not declared in index.json: {unlisted}")

    idx_validator = _sub_schema_validator(repo_root, "siteIndex")
    idx_errs = sorted(idx_validator.iter_errors(index_doc), key=lambda err: list(err.absolute_path))
    if idx_errs:
        first_idx = idx_errs[0]
        loc = ".".join(str(p) for p in first_idx.absolute_path) or "<root>"
        raise ValueError(f"index.json failed siteIndex schema at {loc}: {first_idx.message}")

    excluded_entries = list(index_doc.get("excluded_entries") or [])
    idx_counts = index_doc.get("counts")
    if idx_counts is not None and int(idx_counts["excluded_entries"]) != len(excluded_entries):
        raise ValueError(
            f"index.json counts.excluded_entries ({idx_counts['excluded_entries']}) "
            f"disagrees with excluded_entries ({len(excluded_entries)})"
        )
    for item in excluded_entries:
        pid = str(item["paper_id"])
        if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
            raise ValueError(f"index.json excluded_entries contains demo paper {pid!r}, which must never reach the site")
    excl_file = index_doc.get("exclusions_file")
    if excl_file is not None:
        if not isinstance(excl_file, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+\.csv", excl_file):
            raise ValueError(f"index.json exclusions_file {excl_file!r} is not a safe plain .csv filename")
        excl_path = (export_dir / excl_file).resolve()
        if excl_path.parent != export_dir.resolve() or (export_dir / excl_file).is_symlink():
            raise ValueError(f"index.json exclusions_file {excl_file!r} must stay inside export_dir without symlinks")
    legacy_excluded_count = (
        int(idx_counts["legacy_entries_excluded"])
        if idx_counts is not None
        else (int(points_doc["counts"]["entries_left_out"]) if points_doc else 0)
    )

    papers_by_id: dict[str, dict[str, Any]] = {}
    open_sources_by_id: dict[str, dict[str, Any]] = {}
    sa_sources_by_id: dict[str, dict[str, Any]] = {}
    total_claims_on_pages = 0
    total_associated_genes = 0
    total_genes_with_claims = 0

    for d_doc in diseases:
        d_label = f"{d_doc['disease']['name']} ({d_doc['disease']['id']})"
        total_claims_on_pages += int(d_doc["stats"]["claims_from_papers"])
        total_associated_genes += int(d_doc["stats"]["genes_associated"])
        total_genes_with_claims += int(d_doc["coverage"]["genes_with_claims"])

        for p in d_doc["papers"]:
            pid = p["paper_id"]
            raw_journal = p.get("journal")
            journal = raw_journal.strip() if isinstance(raw_journal, str) and raw_journal.strip() else None
            raw_contrib = p.get("contributor")
            contrib = raw_contrib.strip() if isinstance(raw_contrib, str) and raw_contrib.strip() else None
            entry_rel = _safe_entry_rel(p.get("entry_rel"))
            if pid not in papers_by_id:
                papers_by_id[pid] = {
                    "paper_id": pid,
                    "title": p["title"],
                    "year": p["year"],
                    "journal": journal,
                    "contributor": contrib,
                    "entry_rel": entry_rel,
                    "url": _safe_https_url(p.get("url")),
                    "licence": p.get("licence"),
                    "retracted": bool(p["retracted"]),
                    "claims_in_paper": int(p["claims_in_paper"]),
                    "claims_on_exported_pages": int(p["claims_on_page"]),
                    "diseases": [d_label],
                }
            else:
                papers_by_id[pid]["claims_on_exported_pages"] += int(p["claims_on_page"])
                if papers_by_id[pid]["journal"] is None and journal is not None:
                    papers_by_id[pid]["journal"] = journal
                if papers_by_id[pid]["contributor"] is None and contrib is not None:
                    papers_by_id[pid]["contributor"] = contrib
                if papers_by_id[pid]["entry_rel"] is None and entry_rel is not None:
                    papers_by_id[pid]["entry_rel"] = entry_rel
                if d_label not in papers_by_id[pid]["diseases"]:
                    papers_by_id[pid]["diseases"].append(d_label)

        for src in d_doc["sources"]:
            if "open_core" in src["layers"]:
                open_sources_by_id[src["source"]] = src
        if share_alike:
            for sa in d_doc["share_alike_sources"]:
                sa_sources_by_id[sa["source"]] = sa

    if contributors_doc is not None:
        for prof in contributors_doc["contributors"]:
            cname = prof["contributor"]
            for entry in prof["entries"]:
                pid = entry["paper_id"]
                if pid in papers_by_id:
                    if papers_by_id[pid]["contributor"] is None:
                        papers_by_id[pid]["contributor"] = cname
                    if papers_by_id[pid]["entry_rel"] is None:
                        papers_by_id[pid]["entry_rel"] = _safe_entry_rel(entry.get("entry_rel"))

    papers_list = sorted(papers_by_id.values(), key=lambda x: x["paper_id"])
    total_claims_in_exported_papers = sum(p["claims_in_paper"] for p in papers_list)
    observed_edges = _extract_observed_disease_edges(diseases)

    return {
        "share_alike": share_alike,
        "layers": expected_layers,
        "diseases": diseases,
        "papers": papers_list,
        "open_sources": sorted(open_sources_by_id.values(), key=lambda s: s["source_name"].lower()),
        "share_alike_sources": sorted(sa_sources_by_id.values(), key=lambda s: s["source_name"].lower()),
        "claims_map": claims_map_doc,
        "points": points_doc,
        "contributors": contributors_doc,
        "excluded_entries": excluded_entries,
        "observed_disease_edges": observed_edges,
        "counts": {
            "diseases_exported": len(diseases),
            "papers_in_export": len(papers_list),
            "claims_on_exported_pages": total_claims_on_pages,
            "claims_in_exported_papers": total_claims_in_exported_papers,
            "associated_genes_open_core": total_associated_genes,
            "associated_genes_with_claims": total_genes_with_claims,
            "claims_map_links": int(claims_map_doc["counts"]["links"]) if claims_map_doc else 0,
            "claims_map_edges": int(claims_map_doc["counts"]["edge"]) if claims_map_doc else 0,
            "contributors_with_points": int(points_doc["counts"]["contributors"]) if points_doc else 0,
            "total_points": int(points_doc["counts"]["points"]) if points_doc else 0,
            "excluded_entries": len(excluded_entries),
            "legacy_entries_excluded": legacy_excluded_count,
        },
    }


def load_validated_walkthrough(repo_root: Path) -> dict[str, Any]:
    """Validate the invented KAN-163 v0.2 fixture at build time so the walkthrough stays true to the real check."""
    _ensure_src_on_path(repo_root)
    from a4b.grounding import check_closed_access_grounding, check_quote_grounding
    from a4b.schema_v02 import entry_marks, validate_entry

    entry_dir = repo_root / "tests" / "fixtures" / "kan163_walkthrough_entry"
    text_path = repo_root / "tests" / "fixtures" / "kan163_walkthrough_text.txt"
    if not entry_dir.is_dir() or not text_path.is_file():
        raise FileNotFoundError("KAN-163 walkthrough fixture missing under tests/fixtures/")

    errors = validate_entry(entry_dir, repo_root=repo_root, skip_registry=False)
    if errors:
        raise ValueError(f"KAN-163 walkthrough fixture failed schema_v02 validation: {errors[0]}")

    docs = {
        name: yaml.safe_load((entry_dir / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims")
    }
    marks = entry_marks(docs)
    if marks:
        raise ValueError(f"KAN-163 walkthrough fixture produced unexpected marks: {marks[0]}")

    text = text_path.read_text(encoding="utf-8")
    for claim in docs["claims"]["claims"]:
        loc = claim["locator"]
        if claim["rests_on"] in ("text", "both"):
            sha = loc.get("sentence_sha256")
            anchor = loc.get("short_anchor")
            if not sha or not check_closed_access_grounding(sha, anchor, text):
                raise ValueError(f"KAN-163 walkthrough claim {claim['claim_id']} failed sentence_sha256 grounding")
    for mdl in docs["experiments"]["models"]:
        for md in mdl["models_disease"]:
            if not check_quote_grounding(md["quote"], text):
                raise ValueError(f"KAN-163 walkthrough model {mdl['model_id']} quote not grounded in fixture text")

    return docs


def _is_observational_link(lk: dict[str, Any]) -> bool:
    return not bool(lk["directed"])


def _format_context_summary(ctx: dict[str, Any]) -> str:
    parts: list[str] = []
    for key, label in (
        ("disease", "disease"),
        ("anatomy", "anatomy"),
        ("cell_type", "cell type"),
        ("cell_line", "cell line"),
        ("model", "model"),
        ("taxon", "taxon"),
    ):
        val = ctx.get(key)
        if isinstance(val, list) and val:
            parts.append(f"{label}: {', '.join(str(x) for x in val)}")
        elif isinstance(val, str) and val:
            parts.append(f"{label}: {val}")
    return " \u00b7 ".join(parts) if parts else "context: general"


def _shorten(txt: str, limit: int = 24) -> str:
    s = str(txt)
    return s if len(s) <= limit else (s[: limit - 3].rstrip() + "...")


def _map_link_sort_key(lk: dict[str, Any], nodes_by_id: dict[str, dict[str, Any]]) -> tuple[Any, ...]:
    src = nodes_by_id[lk["source"]]
    tgt = nodes_by_id[lk["target"]]
    n_papers = int(lk["n_papers"])
    n_claims = int(lk["n_claims"])
    max_end_papers = max(int(src["n_papers"]), int(tgt["n_papers"]))
    sum_end_claims = int(src["n_claims"]) + int(tgt["n_claims"])
    return (
        0 if n_papers >= 2 else 1,
        0 if lk["status"] == "edge" else 1,
        -n_papers,
        -n_claims,
        -max_end_papers,
        -sum_end_claims,
        src["label"].lower(),
        tgt["label"].lower(),
        str(lk["key"]),
    )


def _select_map_preview_links(
    links: list[dict[str, Any]],
    nodes_by_id: dict[str, dict[str, Any]],
    cap: int = MAP_PREVIEW_LINK_CAP,
) -> tuple[list[dict[str, Any]], bool]:
    """Sort multi-paper links first and cap rendered links to `cap` for fast map previews."""
    ordered = sorted(links, key=lambda lk: _map_link_sort_key(lk, nodes_by_id))
    return ordered[:cap], len(ordered) > cap


def _render_claims_map_focal_svg(
    cm: dict[str, Any],
    nodes_by_id: dict[str, dict[str, Any]],
    links: list[dict[str, Any]] | None = None,
) -> str:
    """Render a quiet, legible SVG subgraph of the highest-signal nodes & links (edges bold #66FCF1, claims #45A29E)."""
    links = cm["links"] if links is None else links
    if not links:
        return ""

    # Prioritize all multi-paper 'edge' links first, then links connecting the highest-claim hub nodes
    edge_links = [lk for lk in links if lk["status"] == "edge"]
    ranked_nodes = sorted(
        cm["nodes"],
        key=lambda n: (int(n["n_papers"]), int(n["n_claims"]), n["has_registry_id"]),
        reverse=True,
    )
    selected_ids: list[str] = []
    seen_sel: set[str] = set()

    for lk in edge_links[:10]:
        for end_id in (lk["source"], lk["target"]):
            if end_id not in seen_sel and len(selected_ids) < 18:
                seen_sel.add(end_id)
                selected_ids.append(end_id)

    for nd in ranked_nodes:
        if len(selected_ids) >= 18:
            break
        nid = nd["id"]
        if nid not in seen_sel:
            seen_sel.add(nid)
            selected_ids.append(nid)

    drawn_links = [
        lk for lk in links if lk["source"] in seen_sel and lk["target"] in seen_sel
    ]
    # If top hubs aren't mutually connected yet, add primary partner of top 8 hubs so graph shows real links
    if len(drawn_links) < min(6, len(links)):
        for lk in sorted(links, key=lambda x: (x["status"] == "edge", x["n_papers"], x["n_claims"]), reverse=True):
            if len(selected_ids) >= 20:
                break
            for end_id in (lk["source"], lk["target"]):
                if end_id not in seen_sel:
                    seen_sel.add(end_id)
                    selected_ids.append(end_id)
            drawn_links = [
                item for item in links if item["source"] in seen_sel and item["target"] in seen_sel
            ]

    n_sel = len(selected_ids)
    if n_sel == 0:
        return ""

    # Deterministic elliptical ring layout with generous label margins
    cx, cy = 440.0, 175.0
    rx, ry = 310.0, 126.0
    coords: dict[str, tuple[float, float]] = {}
    for i, nid in enumerate(selected_ids):
        angle = -math.pi / 2.0 + (2.0 * math.pi * i) / n_sel
        coords[nid] = (cx + rx * math.cos(angle), cy + ry * math.sin(angle))

    svg_lines: list[str] = []
    for lk in drawn_links[:40]:
        x1, y1 = coords[lk["source"]]
        x2, y2 = coords[lk["target"]]
        obs = _is_observational_link(lk)
        if lk["status"] == "edge":
            dash = ' stroke-dasharray="7,3"' if obs else ""
            svg_lines.append(
                f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                f'style="stroke:var(--accent)" stroke-width="2.8" opacity="0.92"{dash}/>'
            )
        else:
            dash = ' stroke-dasharray="4,4"' if obs else ""
            svg_lines.append(
                f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                f'style="stroke:var(--accent-secondary)" stroke-width="1.35" opacity="0.62"{dash}/>'
            )

    edge_Endpoints = {
        end_id
        for lk in drawn_links
        if lk["status"] == "edge"
        for end_id in (lk["source"], lk["target"])
    }

    svg_nodes: list[str] = []
    for nid in selected_ids:
        nd = nodes_by_id[nid]
        x, y = coords[nid]
        r = 7.5 if nid in edge_Endpoints else 5.5
        stroke_var = "var(--accent)" if nid in edge_Endpoints else "var(--accent-secondary)"
        fill_var = "var(--pos-bg)" if nid in edge_Endpoints else "var(--bg-surface)"
        anchor = "start" if x >= cx + 18 else ("end" if x <= cx - 18 else "middle")
        dx = 11.0 if anchor == "start" else (-11.0 if anchor == "end" else 0.0)
        dy = -11.0 if (anchor == "middle" and y < cy) else (18.0 if anchor == "middle" else 4.5)
        lbl = _shorten(nd["label"], 22)
        svg_nodes.append(
            f'<g class="cmap-node-group" data-cmap-node-label="{e(nd["label"])}">'
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" style="fill:{fill_var};stroke:{stroke_var}" stroke-width="1.8"/>'
            f'<text x="{x + dx:.1f}" y="{y + dy:.1f}" text-anchor="{anchor}" font-size="13" '
            f'style="fill:var(--ink-primary)">{e(lbl)}</text>'
            f"</g>"
        )

    return f"""
    <div class="claims-graph-stage">
      <h3>Focal overview ({len(selected_ids)} highest-connected nodes; click any node to filter)</h3>
      <svg class="map-svg" viewBox="0 0 880 350" role="img" aria-label="Quiet overview graph of top connected claim entities">
        {''.join(svg_lines)}
        {''.join(svg_nodes)}
      </svg>
      <div class="claims-graph-legend">
        <span><span class="legend-swatch-edge"></span>Edge: 2+ independent papers</span>
        <span><span class="legend-swatch-claim"></span>Single-paper claim</span>
        <span><span class="legend-swatch-obs"></span>Association (no direction)</span>
      </div>
    </div>
    """


def _render_observed_disease_section(observed_edges: list[dict[str, Any]]) -> str:
    """Render disease-page observed edges (`observed: true`) with their exact plain-language label."""
    if not observed_edges:
        return ""

    rows_html = []
    for row in observed_edges:
        cids_txt = ", ".join(row["claim_ids"]) if row["claim_ids"] else "linked claim"
        rows_html.append(
            f"""<tr>
              <td><strong>{e(row['disease_name'])}</strong> <span class="code-id muted">{e(row['disease_id'])}</span></td>
              <td>{e(row['source_label'])} &rarr; <strong>{e(row['target_label'])}</strong></td>
              <td class="code-id">{e(cids_txt)}</td>
              <td><span class="obs-tag">Observed in disease</span>: {e(row['plain_label'])}</td>
            </tr>"""
        )

    return f"""
    <section id="disease-observed" class="page-section">
      <div class="section-head">
        <h2>Claims beside public data ({len(observed_edges):,})</h2>
        <span class="muted" style="font-size:var(--text-sm);">{e(OBSERVED_IN_DISEASE_LABEL)}</span>
      </div>
      <div class="table-surface">
        <table class="clean-table">
          <thead>
            <tr>
              <th>Disease view</th>
              <th>Paper to gene link</th>
              <th>Claims</th>
              <th>Meaning</th>
            </tr>
          </thead>
          <tbody>
            {''.join(rows_html)}
          </tbody>
        </table>
      </div>
    </section>
    """


def _render_claims_map_hero(export: dict[str, Any], site_url: str) -> str:
    cm = export["claims_map"]
    if cm is None:
        sub = "Every paper entry merged to main appears here once compiled into claims_map.json."
    else:
        cnt = cm["counts"]
        if cnt["links"] > MAP_PREVIEW_LINK_CAP:
            prefix_txt = f"Preview of top {MAP_PREVIEW_LINK_CAP:,} of {cnt['links']:,}"
        else:
            prefix_txt = f"Map preview: {cnt['links']:,}"
        sub = (
            f"{prefix_txt} {_plural(cnt['links'], 'link')} across {cnt['nodes']:,} {_plural(cnt['nodes'], 'entity', 'entities')} "
            f"from {cnt['claims']:,} {_plural(cnt['claims'], 'claim')} "
            f"({cnt['edge']:,} multi-paper {_plural(cnt['edge'], 'edge')}, {cnt['claim']:,} single-paper {_plural(cnt['claim'], 'claim')})."
        )
    return f"""
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <h1>Claims map across submitted papers</h1>
      <p class="hero-sub">{e(sub)}</p>
      {_render_join_box(site_url, include_controls=False)}
    </section>
    """


def _render_excluded_entries_notice(excluded_entries: list[dict[str, Any]]) -> str:
    """Render a factual notice on Papers and Map pages when stored entries failed validation and were left out."""
    if not excluded_entries:
        return ""
    n = len(excluded_entries)
    noun_verb = "stored paper entry was" if n == 1 else "stored paper entries were"
    items_html = "\n".join(
        f'<li><span class="code-id">{e(item["paper_id"])}</span> '
        f'(<span class="code-id">{e(item["folder"])}</span>, {e(item["stage"])}): '
        f'{e(item["reason"])}</li>'
        for item in excluded_entries
    )
    return f"""
    <div class="progress-surface excluded-entries-notice" data-excluded-entries-notice role="status">
      <strong>{n:,} {noun_verb} left out of this build</strong> after failing validation:
      <ul class="excluded-entries-list">
        {items_html}
      </ul>
    </div>
    """


def _render_claims_map_body(
    export: dict[str, Any],
    papers_href: str = "../papers/index.html",
) -> str:
    cm = export["claims_map"]
    observed_disease_html = _render_observed_disease_section(export["observed_disease_edges"])
    excluded_notice_html = _render_excluded_entries_notice(export.get("excluded_entries") or [])

    if cm is None:
        return f"""
        <section class="page-section">
          <div class="section-head">
            <h2>Biological claims map</h2>
          </div>
          {excluded_notice_html}
          <div class="progress-surface">
            <strong>Not available yet</strong> in this export folder (<span class="code-id">claims_map.json</span> was not included in this export).
          </div>
        </section>
        {observed_disease_html}
        """

    cnt = cm["counts"]
    nodes_by_id = {n["id"]: n for n in cm["nodes"]}
    ind_rules = cm["independence_rules"]

    total_links = len(cm["links"])
    total_undirected = sum(1 for lk in cm["links"] if _is_observational_link(lk))
    preview_links, is_capped = _select_map_preview_links(cm["links"], nodes_by_id, cap=MAP_PREVIEW_LINK_CAP)
    preview_edges = sum(1 for lk in preview_links if lk["status"] == "edge")
    preview_claims = len(preview_links) - preview_edges
    preview_undirected = sum(1 for lk in preview_links if _is_observational_link(lk))

    if is_capped:
        preview_banner_html = (
            f'<div class="progress-surface map-preview-banner" data-map-preview-banner="capped">'
            f'<strong>Map preview:</strong> Showing top {len(preview_links):,} of {total_links:,} map links '
            f'(multi-paper links prioritized) &mdash; preview. '
            f'See <a href="{e(papers_href)}">Papers</a> for the full list.'
            f"</div>"
        )
    else:
        preview_banner_html = (
            f'<div class="progress-surface map-preview-banner" data-map-preview-banner="preview">'
            f'<strong>Map preview</strong> (capped at {MAP_PREVIEW_LINK_CAP:,} links so the page stays fast; '
            f'see <a href="{e(papers_href)}">Papers</a> for the full list).'
            f"</div>"
        )

    focal_svg_html = _render_claims_map_focal_svg(cm, nodes_by_id, links=preview_links)

    rows_html: list[str] = []
    for lk in preview_links:
        src = nodes_by_id[lk["source"]]
        tgt = nodes_by_id[lk["target"]]
        is_edge = lk["status"] == "edge"
        is_undirected = _is_observational_link(lk)
        row_cls = "claim-link-row is-edge" if is_edge else "claim-link-row is-claim"
        arrow_sym = "&rarr;" if lk["directed"] else "&harr;"

        if is_edge:
            status_html = (
                f'<span class="status-pill status-passed">+ Edge ({lk["n_papers"]} {_plural(lk["n_papers"], "paper")}, 2+ independent)</span>'
            )
        else:
            status_html = '<span class="claim-kind-single">Single-paper claim</span>'

        undirected_meta_html = (
            '<span class="obs-tag">association (no direction)</span><span>&middot;</span>'
            if is_undirected
            else ""
        )

        if not lk["directions_agree"]:
            dir_summary = '<span class="status-pill status-refused">x Directions disagree</span>'
        else:
            d0 = lk["directions"][0]
            if d0 == "increase":
                dir_summary = '<span style="color:var(--pos-fg);">+ increase</span>'
            elif d0 == "decrease":
                dir_summary = '<span style="color:var(--neg-fg);">- decrease</span>'
            elif d0 == "null":
                dir_summary = '<span class="muted">0 no change</span>'
            else:
                dir_summary = f'<span class="muted">{e(d0.replace("_", " "))}</span>'

        ctx_txt = _format_context_summary(lk["context"])
        rule_txt = ind_rules.get(lk["independence_rule"], lk["independence_rule"])

        paper_blocks: list[str] = []
        for p in lk["papers"]:
            yr = f" ({p['year']})" if p["year"] is not None else ""
            ds_txt = (
                "datasets: " + ", ".join(p["dataset_ids"])
                if p["dataset_ids"]
                else "no dataset ID in this entry"
            )
            claim_items = []
            for cl in p["claims"]:
                claim_items.append(
                    f'<li><span class="code-id">{e(cl["claim_id"])}</span>: '
                    f'{e(cl["predicate_label"])} &middot; <strong>{e(cl["direction_label"])}</strong> '
                    f'&middot; <span class="muted">{e(cl["significance_label"])}</span></li>'
                )
            paper_blocks.append(
                f"""<div class="claim-paper-block">
                  <div><strong class="code-id">{e(p['paper_id'])}</strong>{e(yr)} &middot; <span class="code-id muted">{e(ds_txt)}</span></div>
                  <ul class="claim-sublist">{''.join(claim_items)}</ul>
                </div>"""
            )

        src_key_note = f' <span class="code-id muted">({e(src["key"])})</span>' if src["has_registry_id"] else ""
        tgt_key_note = f' <span class="code-id muted">({e(tgt["key"])})</span>' if tgt["has_registry_id"] else ""

        rows_html.append(
            f"""<details class="{row_cls}" data-cmap-link data-cmap-status="{e(lk['status'])}" data-cmap-undirected="{'1' if is_undirected else '0'}">
              <summary>
                <span class="claim-link-main">
                  <strong>{e(src['label'])}</strong>{src_key_note}
                  <span class="claim-link-verb">{arrow_sym} {e(lk['predicate_family_label'])}</span>
                  <strong>{e(tgt['label'])}</strong>{tgt_key_note}
                </span>
                <span class="claim-link-meta">
                  {status_html}
                  <span>&middot;</span>
                  {undirected_meta_html}
                  {dir_summary}
                  <span>&middot;</span>
                  <span>{lk['n_papers']} {_plural(lk['n_papers'], 'paper')}, {lk['n_claims']} {_plural(lk['n_claims'], 'claim')}</span>
                </span>
              </summary>
              <div class="claim-link-detail">
                <div class="muted" style="margin-bottom:var(--s-2);">
                  {e(ctx_txt)} &middot; Independence rule: {e(rule_txt)}
                </div>
                {''.join(paper_blocks)}
              </div>
            </details>"""
        )

    left_out_html = ""
    if cnt["left_out"] > 0:
        reason_counts: dict[str, int] = {}
        for item in cm["left_out"]:
            raw_reason = str(item["reason"])
            r_txt = LEGACY_LEFT_OUT_REASON_PUBLIC if raw_reason == LEGACY_LEFT_OUT_REASON_RAW else raw_reason
            reason_counts[r_txt] = reason_counts.get(r_txt, 0) + 1
        reasons_str = "; ".join(f"{e(r_txt)} ({r_cnt:,})" for r_txt, r_cnt in reason_counts.items())
        reason_clause = f" ({reasons_str})" if reasons_str else ""
        left_out_html = (
            f'<p class="muted" style="font-size:var(--text-sm);margin-top:var(--s-3);">'
            f'{cnt["left_out"]:,} {_plural(cnt["left_out"], "claim")} left out{reason_clause}. '
            f"{e(cm['authors'])}</p>"
        )
    else:
        left_out_html = (
            f'<p class="muted" style="font-size:var(--text-sm);margin-top:var(--s-3);">{e(cm["authors"])}</p>'
        )

    return f"""
    <section class="page-section" style="border-top:none;padding-top:var(--s-2);" data-claims-map>
      <div class="metrics-row" style="margin-bottom:var(--s-4);">
        <div class="metric-item">
          <div class="metric-value">{cnt['links']:,}</div>
          <div class="metric-label">Normalised claim links ({cnt['nodes']:,} entities)</div>
        </div>
        <div class="metric-item">
          <div class="metric-value">{cnt['edge']:,}</div>
          <div class="metric-label">Multi-paper edges (2+ independent papers)</div>
        </div>
        <div class="metric-item">
          <div class="metric-value">{cnt['claim']:,}</div>
          <div class="metric-label">Single-paper claims</div>
        </div>
        <div class="metric-item">
          <div class="metric-value">{total_undirected:,}</div>
          <div class="metric-label">Associations (no direction)</div>
        </div>
      </div>

      {excluded_notice_html}
      {preview_banner_html}
      {focal_svg_html}

      <div class="section-head">
        <h2>Inspect links, papers, and claims</h2>
        <span id="claims-map-count" class="muted" style="font-size:var(--text-sm);">{len(preview_links):,} of {len(preview_links):,} links shown</span>
      </div>

      <div class="search-toolbar">
        <div class="segmented-bar" role="tablist" aria-label="Filter claims map links">
          <button type="button" class="seg-tab" role="tab" aria-selected="true" data-cmap-tab="all">All ({len(preview_links):,})</button>
          <button type="button" class="seg-tab" role="tab" aria-selected="false" data-cmap-tab="edge">Edges: 2+ papers ({preview_edges:,})</button>
          <button type="button" class="seg-tab" role="tab" aria-selected="false" data-cmap-tab="claim">Single-paper ({preview_claims:,})</button>
          <button type="button" class="seg-tab" role="tab" aria-selected="false" data-cmap-tab="undirected">Associations, no direction ({preview_undirected:,})</button>
        </div>
        <input id="claims-map-filter" class="search-field" type="search" placeholder="Filter by gene, disease, CURIE, or PMCID..." />
      </div>

      <div class="claims-ledger">
        {''.join(rows_html)}
      </div>
      {left_out_html}
    </section>
    {observed_disease_html}
    """


def _render_agent_strip(sample_preview_rows: bool, github_repo: str) -> str:
    """Slim horizontal scrolling strip of agents at work (sample in specimens; GitHub REST API + sessionStorage in alpha)."""
    if sample_preview_rows:
        items_html = "\n".join(
            f"""<li class="agent-strip-item">
              <span class="code-id">{e(r['handle'])}</span>
              <span class="agent-strip-sep">&middot;</span>
              <span class="muted">{e(r['agent'])}</span>
              <span class="agent-strip-sep">&middot;</span>
              <span class="code-id">{e(r['paper'])}</span>
              <span class="agent-strip-sep">&middot;</span>
              <span class="agent-strip-action">{e(r['action'])}</span>
            </li>"""
            for r in SAMPLE_AGENT_STRIP_ROWS
        )
        return f"""
        <div class="agent-strip" data-agent-strip data-strip-mode="sample" data-github-repo="">
          <span class="agent-strip-label">Agents at work (sample)</span>
          <div class="agent-strip-viewport">
            <ul class="agent-strip-track" data-agent-track>
              {items_html}
            </ul>
          </div>
        </div>
        """

    initial_notice = (
        f"Loading open and recently merged pull requests from {github_repo}..."
        if github_repo
        else "Public GitHub repository not configured yet; no live pull requests shown."
    )
    return f"""
    <div class="agent-strip" data-agent-strip data-strip-mode="github" data-github-repo="{e(github_repo)}">
      <span class="agent-strip-label">Agents at work</span>
      <div class="agent-strip-viewport">
        <ul class="agent-strip-track" data-agent-track>
          <li class="agent-strip-fallback">{e(initial_notice)}</li>
        </ul>
      </div>
    </div>
    """


def _render_walkthrough_cinema() -> str:
    """Plain-word animated walkthrough feeding a bespoke drawn inline SVG graph map in the 5-colour palette."""
    return """
    <div id="walkthrough" class="wt-cinema" data-walkthrough>
      <div class="wt-Grid">
        <div class="wt-flyer" data-wt-flyer aria-hidden="true">Kestrelin-1 loss -&gt; raises Orbulin-B (+3.4x)</div>

        <!-- Left column: Invented paper source scenes -->
        <div class="wt-source-col">
          <div class="wt-scene-stack">
            <div class="wt-scene is-visible" data-wt-scene="prose">
              <h3>Invented paper excerpt: Vellamo and Okafor (2026)</h3>
              <p class="muted" style="font-size:var(--text-sm);">
                Illustration using an invented paper and invented gene names, not a real study.
              </p>
              <div class="wt-manuscript">
                <p>
                  We disrupted Kestrelin-1 in six independent dish cultures per group to model Veloren syndrome.
                  <span class="wt-phrase is-lit-pos" data-wt-phrase="b1">Loss of Kestrelin-1 raised Orbulin-B mRNA 3.4-fold compared with control cultures (p = 0.0008).</span>
                  <span class="wt-phrase" data-wt-phrase="b2">Loss of Kestrelin-1 did not change cell viability at 48 hours (p = 0.64).</span>
                </p>
                <p style="margin-bottom:0;">
                  We then tested small-molecule rescue in the same dish model.
                  <span class="wt-phrase" data-wt-phrase="b3">Adding compound ZV-04 reduced swollen vesicle area by 41% in Kestrelin-1-deficient cultures (p = 0.0021).</span>
                </p>
              </div>
            </div>

            <div class="wt-scene" data-wt-scene="figure">
              <h3>Figure 2B from the same invented paper</h3>
              <p class="muted" style="font-size:var(--text-sm);">
                Palmin-2 carries two stars in the chart even though the prose never mentions it. The agent reads the figure directly and skips the unmarked Driftin-1 bar.
              </p>
              <svg class="map-svg" viewBox="0 0 460 220" role="img" aria-label="Invented Figure 2B bar chart">
                <line x1="54" y1="24" x2="54" y2="172" style="stroke:var(--accent-secondary)" stroke-width="1.4"/>
                <line x1="54" y1="172" x2="432" y2="172" style="stroke:var(--accent-secondary)" stroke-width="1.4"/>
                <line x1="54" y1="132" x2="432" y2="132" style="stroke:var(--line-hair)" stroke-dasharray="4,4"/>
                <text x="16" y="176" font-size="13" style="fill:var(--ink-secondary)">0x</text>
                <text x="16" y="136" font-size="13" style="fill:var(--ink-secondary)">1x</text>
                <text x="16" y="56" font-size="13" style="fill:var(--ink-secondary)">3x</text>

                <rect x="78" y="132" width="28" height="40" rx="4" style="fill:var(--bg-inset);stroke:var(--accent-secondary)"/>
                <rect x="112" y="38" width="28" height="134" rx="4" style="fill:var(--pos-fg)"/>
                <circle cx="126" cy="46" r="3" style="fill:var(--bg-page)"/>
                <circle cx="121" cy="34" r="3" style="fill:var(--pos-fg)"/>
                <text x="113" y="26" font-size="15.5" font-weight="700" style="fill:var(--pos-fg)">***</text>
                <text x="76" y="194" font-size="13" font-weight="500" style="fill:var(--ink-primary)">Orbulin-B</text>

                <rect x="190" y="34" width="106" height="172" rx="8" style="fill:var(--fig-bg);stroke:var(--accent-secondary)" stroke-width="1.5" stroke-dasharray="5,3"/>
                <rect x="206" y="132" width="28" height="40" rx="4" style="fill:var(--bg-surface);stroke:var(--accent-secondary)"/>
                <rect x="242" y="68" width="28" height="104" rx="4" style="fill:var(--fig-fg)"/>
                <circle cx="256" cy="74" r="3" style="fill:var(--bg-page)"/>
                <circle cx="251" cy="64" r="3" style="fill:var(--fig-fg)"/>
                <text x="246" y="56" font-size="15.5" font-weight="700" style="fill:var(--fig-fg)">**</text>
                <text x="208" y="194" font-size="13" font-weight="600" style="fill:var(--fig-fg)">Palmin-2</text>

                <rect x="334" y="132" width="28" height="40" rx="4" style="fill:var(--bg-inset);stroke:var(--line-hair)"/>
                <rect x="368" y="126" width="28" height="46" rx="4" style="fill:var(--null-bg);stroke:var(--line-hair)" stroke-dasharray="3,3"/>
                <text x="338" y="194" font-size="13" style="fill:var(--ink-secondary)">Driftin-1</text>
              </svg>
            </div>

            <div class="wt-scene" data-wt-scene="table">
              <h3>What the agent submits (4 claims across 2 experiments)</h3>
              <p class="muted" style="font-size:var(--text-sm);">
                The entry records the four findings above alongside experiment accessions <span class="code-id">SYN000000</span> and <span class="code-id">Table_S1_vesicle_summary.tsv</span> (6 independent cultures per group).
              </p>
              <div class="table-surface">
                <table class="clean-table">
                  <thead>
                    <tr>
                      <th>Readout</th>
                      <th>Direction and effect</th>
                      <th>Reported p and source</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr><td><strong>Orbulin-B</strong></td><td>+3.4x raised</td><td>p = 0.0008 (Results, Figure 2A)</td></tr>
                    <tr><td>Cell viability</td><td class="muted">No change (null)</td><td class="muted">p = 0.64 (Results, 48 h)</td></tr>
                    <tr><td><strong>Palmin-2</strong></td><td>+2.6x raised</td><td>p &lt; 0.01 (Figure 2B only)</td></tr>
                    <tr><td><strong>Swollen vesicle area</strong></td><td>-41% reduced</td><td>p = 0.0021 (Results, Figure 2C)</td></tr>
                  </tbody>
                </table>
              </div>
            </div>
          </div>

          <div class="muted" style="font-size:var(--text-sm);">
            All names, identifiers, and numbers in this walk-through are invented for illustration.
          </div>
        </div>

        <!-- Right column: Bespoke Drawn Inline SVG Knowledge Map -->
        <div class="wt-map-col">
          <h3>Growing biological map (invented illustration)</h3>
          <svg class="map-svg" viewBox="0 0 600 356" role="img" aria-label="Drawn network map assembled from the invented paper">
            <defs>
              <marker id="arrow-pos" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                <path d="M 0 1 L 9 5 L 0 9 z" style="fill:var(--pos-fg)"/>
              </marker>
              <marker id="arrow-fig" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                <path d="M 0 1 L 9 5 L 0 9 z" style="fill:var(--accent-secondary)"/>
              </marker>
              <marker id="arrow-neg" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                <path d="M 1 1 L 9 5 L 1 9" fill="none" style="stroke:var(--neg-fg)" stroke-width="1.8"/>
              </marker>
              <marker id="arrow-muted" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                <path d="M 0 1 L 9 5 L 0 9 z" style="fill:var(--accent-secondary)"/>
              </marker>
            </defs>

            <g opacity="0.38">
              <circle cx="46" cy="48" r="5" style="fill:var(--accent-secondary)"/>
              <circle cx="132" cy="32" r="4" style="fill:var(--accent-secondary)"/>
              <circle cx="52" cy="316" r="5" style="fill:var(--accent-secondary)"/>
              <circle cx="304" cy="332" r="4" style="fill:var(--accent-secondary)"/>
              <line x1="46" y1="48" x2="90" y2="138" style="stroke:var(--line-hair)" stroke-width="1.2"/>
              <line x1="132" y1="32" x2="90" y2="138" style="stroke:var(--line-hair)" stroke-width="1.2"/>
              <line x1="52" y1="316" x2="90" y2="206" style="stroke:var(--line-hair)" stroke-width="1.2"/>
              <line x1="304" y1="332" x2="256" y2="280" style="stroke:var(--line-hair)" stroke-width="1.2"/>
            </g>

            <path class="map-edge-reveal is-drawn" data-map-part="m-root" d="M 156 166 C 180 166, 182 114, 206 114" fill="none" style="stroke:var(--accent-secondary)" stroke-width="1.8" marker-end="url(#arrow-muted)"/>
            <path class="map-edge-reveal is-drawn" data-map-part="m-zv04" d="M 156 184 C 180 184, 182 252, 206 252" fill="none" style="stroke:var(--accent-secondary)" stroke-width="1.8" marker-end="url(#arrow-muted)"/>
            <path class="map-edge-reveal is-drawn" data-map-part="m-orbulin" d="M 362 104 C 392 104, 396 54, 426 54" fill="none" style="stroke:var(--pos-fg)" stroke-width="2.2" marker-end="url(#arrow-pos)"/>
            <path class="map-edge-reveal is-drawn" data-map-part="m-palmin" d="M 362 114 C 392 114, 396 134, 426 134" fill="none" style="stroke:var(--accent-secondary)" stroke-width="2.2" marker-end="url(#arrow-fig)"/>
            <path class="map-edge-reveal is-drawn" data-map-part="m-viability" d="M 362 124 C 392 124, 396 214, 426 214" fill="none" style="stroke:var(--null-fg)" stroke-width="1.8" stroke-dasharray="3,4" marker-end="url(#arrow-muted)"/>
            <path class="map-edge-reveal is-drawn" data-map-part="m-vesicle" d="M 362 252 C 392 252, 396 294, 426 294" fill="none" style="stroke:var(--neg-fg)" stroke-width="2.2" stroke-dasharray="7,4" marker-end="url(#arrow-neg)"/>

            <g class="map-node-reveal is-drawn" data-map-part="m-root">
              <rect x="16" y="138" width="140" height="68" rx="10" style="fill:var(--bg-surface);stroke:var(--accent)" stroke-width="1.8"/>
              <circle cx="36" cy="162" r="7" style="fill:var(--accent-soft);stroke:var(--accent)" stroke-width="1.5"/>
              <text x="50" y="167" font-size="15.5" font-weight="600" style="fill:var(--ink-primary)">Veloren</text>
              <text x="28" y="190" font-size="13" style="fill:var(--ink-secondary)">Dish model (n = 6)</text>
            </g>

            <g class="map-node-reveal is-drawn" data-map-part="m-kestrelin">
              <rect x="206" y="86" width="156" height="56" rx="10" style="fill:var(--bg-surface);stroke:var(--accent-secondary)" stroke-width="1.5"/>
              <text x="220" y="110" font-size="15.5" font-weight="600" style="fill:var(--ink-primary)">Kestrelin-1</text>
              <text x="220" y="129" font-size="13" style="fill:var(--ink-secondary)">Gene disrupted</text>
            </g>

            <g class="map-node-reveal is-drawn" data-map-part="m-zv04">
              <rect x="206" y="224" width="156" height="56" rx="10" style="fill:var(--bg-surface);stroke:var(--accent-secondary)" stroke-width="1.5"/>
              <text x="218" y="248" font-size="15.5" font-weight="600" style="fill:var(--ink-primary)">Compound ZV-04</text>
              <text x="218" y="267" font-size="13" style="fill:var(--ink-secondary)">24 h treatment</text>
            </g>

            <g class="map-node-reveal is-drawn" data-map-part="m-orbulin">
              <rect x="426" y="26" width="160" height="56" rx="10" style="fill:var(--pos-bg);stroke:var(--pos-fg)" stroke-width="1.6"/>
              <text x="440" y="50" font-size="15.5" font-weight="600" style="fill:var(--ink-primary)">Orbulin-B</text>
              <text x="440" y="69" font-size="13" font-weight="600" style="fill:var(--pos-fg)">+3.4x raised</text>
            </g>

            <g class="map-node-reveal is-drawn" data-map-part="m-palmin">
              <rect x="426" y="106" width="160" height="56" rx="10" style="fill:var(--fig-bg);stroke:var(--accent-secondary)" stroke-width="1.6"/>
              <text x="440" y="130" font-size="15.5" font-weight="600" style="fill:var(--ink-primary)">Palmin-2</text>
              <text x="440" y="149" font-size="13" font-weight="600" style="fill:var(--fig-fg)">+2.6x (figure only)</text>
            </g>

            <g class="map-node-reveal is-drawn" data-map-part="m-viability">
              <rect x="426" y="186" width="160" height="56" rx="10" style="fill:var(--null-bg);stroke:var(--line-hair)" stroke-width="1.4" stroke-dasharray="3,3"/>
              <text x="440" y="210" font-size="15.5" font-weight="600" style="fill:var(--ink-primary)">Cell viability</text>
              <text x="440" y="229" font-size="13" style="fill:var(--ink-secondary)">No change (p = 0.64)</text>
            </g>

            <g class="map-node-reveal is-drawn" data-map-part="m-vesicle">
              <rect x="426" y="266" width="160" height="56" rx="10" style="fill:var(--neg-bg);stroke:var(--neg-fg)" stroke-width="1.6" stroke-dasharray="6,3"/>
              <text x="440" y="290" font-size="15.5" font-weight="600" style="fill:var(--ink-primary)">Vesicle area</text>
              <text x="440" y="309" font-size="13" font-weight="600" style="fill:var(--neg-fg)">-41% reduced</text>
            </g>

            <g class="map-node-reveal is-drawn" data-map-part="m-table">
              <rect x="206" y="310" width="194" height="34" rx="17" style="fill:var(--bg-surface);stroke:var(--accent)" stroke-width="1.4"/>
              <text x="220" y="332" font-size="13" font-weight="500" style="fill:var(--accent)">4 claims &middot; SYN000000</text>
            </g>
          </svg>
        </div>
      </div>

      <div class="wt-footer-bar">
        <div class="segmented-bar" role="tablist" aria-label="Walkthrough chapters">
          <button type="button" class="seg-tab" role="tab" aria-selected="true" data-wt-tab="prose">Paper text</button>
          <button type="button" class="seg-tab" role="tab" aria-selected="false" data-wt-tab="figure">Figure catch</button>
          <button type="button" class="seg-tab" role="tab" aria-selected="false" data-wt-tab="table">Entered claims</button>
          <button type="button" class="seg-tab" role="tab" aria-selected="false" data-wt-tab="all">Complete map</button>
        </div>
        <div class="wt-caption-line" data-wt-caption>
          Complete map from one invented paper: three text claims and one figure-only catch across two experiments.
        </div>
        <button type="button" class="wt-replay-link" data-wt-replay>Replay animation</button>
      </div>
    </div>
    """


def _render_shell(
    title: str,
    active_nav: str,
    depth: int,
    hero_html: str,
    body_html: str,
    built_at: str,
    with_hero_graph: bool = False,
    single_file_css: str | None = None,
    single_file_js: str | None = None,
    single_file_nav_mode: str | None = None,
    enable_alpha_service: bool = False,
    brand_icon_svg: str = "",
    favicon_data_uri: str | None = None,
    site_url: str = DEFAULT_SITE_URL,
    page_rel_path: str = "",
    description: str = META_DESCRIPTION,
    og_title: str | None = None,
    og_image_rel: str = OG_IMAGE_REL,
) -> str:
    if single_file_css is not None:
        if single_file_nav_mode == "walkthrough":
            home_href = "home.html"
            papers_href = "home.html#records"
            map_href = "claims_map.html"
            desk_href = "home.html#records"
            wt_href = "#walkthrough"
            points_href = "home.html#contributors"
            join_href = "home.html#join-guide"
            join_txt_href = "home.html#top"
        elif single_file_nav_mode == "map":
            home_href = "home.html"
            papers_href = "home.html#records"
            map_href = "#top"
            desk_href = "home.html#records"
            wt_href = "walkthrough.html"
            points_href = "home.html#contributors"
            join_href = "home.html#join-guide"
            join_txt_href = "home.html#top"
        else:
            home_href = "#top"
            papers_href = "#records"
            map_href = "claims_map.html"
            desk_href = "#records"
            wt_href = "#walkthrough"
            points_href = "#contributors"
            join_href = "#join-guide"
            join_txt_href = "#top"
        if not favicon_data_uri:
            raise ValueError("single-file build requires favicon_data_uri")
        head_icon = f'<link rel="icon" type="image/svg+xml" href="{e(favicon_data_uri)}" />'
        head_styles = f"<style>\n{single_file_css}\n</style>"
        foot_scripts = f"<script>\n{single_file_js or ''}\n</script>"
    else:
        prefix = "../" * depth
        home_href = f"{prefix}index.html"
        papers_href = f"{prefix}papers/index.html"
        map_href = f"{prefix}map/index.html"
        desk_href = f"{prefix}desk/index.html"
        wt_href = f"{prefix}walkthrough/index.html"
        points_href = f"{prefix}points/index.html"
        join_href = f"{prefix}join/index.html"
        join_txt_href = f"{prefix}join.txt"
        head_icon = f'<link rel="icon" type="image/svg+xml" href="{prefix}assets/favicon.svg" />'
        head_styles = (
            f'<link rel="stylesheet" href="{prefix}assets/tokens.css" />\n'
            f'  <link rel="stylesheet" href="{prefix}assets/site.css" />'
        )
        foot_scripts = f'<script src="{prefix}assets/app.js"></script>'

    def _cls(key: str) -> str:
        return ' class="is-active"' if key == active_nav else ""

    alpha_signin = ""
    if enable_alpha_service:
        alpha_signin = '<a class="signin-trigger" href="#signin">Sign in with GitHub</a>'

    header_block = f"""<header class="site-header">
    <div class="container header-inner">
      <a class="brand" href="{e(home_href)}">
        {brand_icon_svg}
        <span class="brand-wordmark">{e(SITE_NAME)}</span>
      </a>
      <nav class="nav-bar" aria-label="Primary">
        <a href="{e(home_href)}"{_cls("home")}>Home</a>
        <a href="{e(papers_href)}"{_cls("papers")}>Papers</a>
        <a href="{e(map_href)}"{_cls("map")}>Map</a>
        <a href="{e(desk_href)}"{_cls("desk")}>Diseases</a>
        <a href="{e(wt_href)}"{_cls("walkthrough")}>Walkthrough</a>
        <a href="{e(points_href)}"{_cls("points")}>Points</a>
        <a href="{e(join_href)}"{_cls("join")}>Join</a>
        {alpha_signin}
      </nav>
    </div>
  </header>"""

    if with_hero_graph:
        top_stage = f"""<div class="hero-backdrop-wrap">
    <canvas class="hero-graph-bg" data-hero-canvas aria-hidden="true"></canvas>
    {header_block}
    <div class="container">
      {hero_html}
    </div>
  </div>"""
        main_inner = body_html
    else:
        top_stage = header_block
        main_inner = hero_html + body_html

    public_base = _public_site_url(site_url)
    clean_rel = page_rel_path.lstrip("/")
    page_url = f"{public_base}/{clean_rel}" if clean_rel else f"{public_base}/"
    og_image_url = f"{public_base}/{og_image_rel.lstrip('/')}"
    resolved_og_title = og_title if og_title is not None else f"{title} | {SITE_NAME}"

    return f"""<!DOCTYPE html>
<html lang="en" id="top">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="robots" content="noindex, nofollow" />
  <meta name="description" content="{e(description)}" />
  <meta property="og:site_name" content="{e(SITE_NAME)}" />
  <meta property="og:type" content="website" />
  <meta property="og:title" content="{e(resolved_og_title)}" />
  <meta property="og:description" content="{e(description)}" />
  <meta property="og:url" content="{e(page_url)}" />
  <meta property="og:image" content="{e(og_image_url)}" />
  <meta name="twitter:card" content="summary_large_image" />
  <meta name="twitter:title" content="{e(resolved_og_title)}" />
  <meta name="twitter:description" content="{e(description)}" />
  <meta name="twitter:image" content="{e(og_image_url)}" />
  <title>{e(title)} | {e(SITE_NAME)}</title>
  {head_icon}
  {head_styles}
</head>
<body>
  {top_stage}
  <main class="container">
    {main_inner}
  </main>
  <footer class="site-footer">
    <div class="container footer-row">
      <span>{e(SITE_NAME)} &middot; Open-core data under CC BY 4.0 &middot; Code under MIT</span>
      <span>Last built {e(built_at)} &middot; Early research record &mdash; agent-extracted, not peer-reviewed or medical advice &middot; <a href="{e(join_txt_href)}">join.txt</a></span>
    </div>
  </footer>
  {foot_scripts}
</body>
</html>
"""


def _load_in_progress_doc(path: Path) -> dict[str, Any]:
    """Load and validate an ``in_progress.json`` summary written by ``scripts/count_in_progress_prs.py``."""
    doc = _load_json_strict(path)
    if not isinstance(doc, dict):
        raise ValueError(f"{path.name} must be a JSON object")

    status = doc.get("status", "ok")
    if status not in ("ok", "unavailable"):
        raise ValueError(f"{path.name} status must be 'ok' or 'unavailable', got {status!r}")

    drafts: int | None = None
    open_prs: int | None = None
    if status == "ok":
        raw_drafts = doc.get("in_progress_drafts")
        if not isinstance(raw_drafts, int) or isinstance(raw_drafts, bool) or raw_drafts < 0:
            raise ValueError(f"{path.name} in_progress_drafts must be a non-negative integer")
        drafts = raw_drafts
        raw_open = doc.get("open_prs")
        if raw_open is not None:
            if not isinstance(raw_open, int) or isinstance(raw_open, bool) or raw_open < 0:
                raise ValueError(f"{path.name} open_prs must be a non-negative integer or null")
            open_prs = raw_open

    checked_label = ""
    raw_checked = doc.get("checked_at")
    if raw_checked is not None:
        if not isinstance(raw_checked, str) or not raw_checked.strip():
            raise ValueError(f"{path.name} checked_at must be a non-empty string when provided")
        text = raw_checked.strip()
        iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            dt = datetime.fromisoformat(iso_text)
        except ValueError:
            checked_label = text
        else:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            checked_label = dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    return {
        "status": status,
        "in_progress_drafts": drafts,
        "open_prs": open_prs,
        "checked_label": checked_label,
    }


def _render_in_progress_note(in_progress: dict[str, Any] | None) -> str:
    if in_progress is None:
        return ""
    checked_label = in_progress["checked_label"]
    suffix = f" &middot; updated {e(checked_label)}" if checked_label else ""
    if in_progress["status"] == "unavailable":
        dot_cls = "hero-live-dot is-unavailable"
        label = f"In-progress count unavailable right now{suffix}"
    else:
        n = int(in_progress["in_progress_drafts"])
        dot_cls = "hero-live-dot is-active" if n > 0 else "hero-live-dot"
        label = f"{n:,} {_plural(n, 'paper')} in progress right now{suffix}"
    return (
        f'\n      <p class="hero-live-note" data-in-progress-note>'
        f'<span class="hero-live-pill"><span class="{dot_cls}" aria-hidden="true"></span>'
        f'<span>{label}</span></span></p>'
    )


def _render_home_hero(
    export: dict[str, Any],
    site_url: str,
    sample_preview_rows: bool,
    github_repo: str,
    join_href: str,
    in_progress: dict[str, Any] | None = None,
) -> str:
    c = export["counts"]
    n_p = c["papers_in_export"]
    n_c = c["claims_in_exported_papers"]
    live_note = _render_in_progress_note(in_progress)
    home_share_url = f"{_public_site_url(site_url)}/"
    home_tweet_text = (
        "Agents4Bio: An open map of biology, built by agents. "
        "Point your coding agent at a biology paper and add its claims to a shared, checked map."
    )
    return f"""
    <section class="hero-opening">
      <h1>An open map of biology, built by agents.</h1>
      <p class="hero-sub">
        Point your coding agent at a paper and its public data to add its claims, figure results, and datasets (<span class="hero-count">{n_p:,}</span> {_plural(n_p, "paper")}, <span class="hero-count">{n_c:,}</span> {_plural(n_c, "claim")} so far; <a href="{e(join_href)}">how to join</a>).
      </p>{live_note}
      {_render_join_box(site_url, include_controls=True)}
      {_render_share_bar(home_share_url, home_tweet_text, label="Share")}
      {_render_agent_strip(sample_preview_rows=sample_preview_rows, github_repo=github_repo)}
      {_render_worked_example(join_href=join_href, full_schema=False)}
    </section>
    """


def _contributor_link_html(
    contributor: str | None,
    contributor_slugs: dict[str, str] | None,
    *,
    prefix: str = "",
    missing_label: str = "Not recorded",
) -> str:
    if not contributor:
        return f'<span class="muted">{e(missing_label)}</span>'
    if contributor_slugs:
        slug = contributor_slugs.get(contributor)
        if slug is None:
            cf = contributor.casefold()
            for name, candidate_slug in contributor_slugs.items():
                if name.casefold() == cf:
                    slug = candidate_slug
                    break
        if slug is not None:
            return (
                f'<a class="code-id contributor-link" href="{e(prefix)}contributors/{e(slug)}/index.html">'
                f"{e(contributor)}</a>"
            )
    return f'<span class="code-id">{e(contributor)}</span>'


def _render_points_table_block(
    points_doc: dict[str, Any] | None,
    *,
    prefix: str = "",
    contributor_slugs: dict[str, str] | None = None,
) -> str:
    """Render the one-sentence points rule, unverified caveat, and contributor table (or empty notice with no table)."""
    if points_doc is None:
        return """
        <div class="progress-surface">
          <strong>Not available yet</strong> in this export folder (<span class="code-id">points.json</span> was not included in this export).
        </div>
        """

    _ensure_src_on_path(Path(__file__).resolve().parents[1])
    from a4b import site as a4b_site

    w_paper = int(points_doc["weights"]["paper"])
    w_claim = int(points_doc["weights"]["claim"])
    cap = int(a4b_site.MAX_CLAIM_POINTS_PER_PAPER)
    rule_html = (
        f'<p class="muted">'
        f'Each paper entry counts for {w_paper:,} {_plural(w_paper, "point")} plus '
        f'{w_claim:,} {_plural(w_claim, "point")} per claim entered '
        f'(capped at {cap:,} claim {_plural(cap, "point")} per paper). '
        f'Claims are not yet verified, so points count entries, not correctness.'
        f'</p>'
    )

    left_out_n = int(points_doc["counts"]["entries_left_out"])
    if left_out_n > 0:
        noun_verb = (
            "legacy entry is"
            if left_out_n == 1
            else "legacy entries are"
        )
        left_out_html = (
            f'\n    <p class="muted" style="margin-top:var(--s-2);">'
            f"{left_out_n:,} {noun_verb} left out of this count.</p>"
        )
    else:
        left_out_html = ""

    rows = points_doc["rows"]
    if not rows:
        return f"""
        {rule_html}
        <div class="progress-surface">
          No paper entries are in the repository yet, so there are no contributor points to show.
        </div>{left_out_html}
        """

    body_rows = []
    for r in rows:
        if r["contributor"] is None:
            who_html = f'<span class="muted">{e(r["contributor_label"])}</span>'
        else:
            who_html = _contributor_link_html(r["contributor"], contributor_slugs, prefix=prefix)
        body_rows.append(
            f"""<tr>
              <td>{who_html}</td>
              <td>{int(r['papers']):,}</td>
              <td>{int(r['claims']):,}</td>
              <td><strong>{int(r['points']):,}</strong></td>
            </tr>"""
        )

    return f"""
    {rule_html}
    <div class="table-surface">
      <table class="clean-table">
        <thead>
          <tr>
            <th>Contributor</th>
            <th>Papers entered</th>
            <th>Claims entered</th>
            <th>Points</th>
          </tr>
        </thead>
        <tbody>
          {''.join(body_rows)}
        </tbody>
      </table>
    </div>{left_out_html}
    """


def _render_points_hero(export: dict[str, Any], site_url: str) -> str:
    pts = export["points"]
    if pts is None or pts["counts"]["papers"] == 0:
        sub = "Merged paper entries appear here with their paper, claim, and point totals."
    else:
        cnt = pts["counts"]
        sub = (
            f"{cnt['contributors']:,} {_plural(cnt['contributors'], 'contributor')} across "
            f"{cnt['papers']:,} {_plural(cnt['papers'], 'paper')} and "
            f"{cnt['claims']:,} {_plural(cnt['claims'], 'claim')} "
            f"({cnt['points']:,} total {_plural(cnt['points'], 'point')})."
        )
    return f"""
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <h1>Contributor points</h1>
      <p class="hero-sub">{e(sub)}</p>
      {_render_join_box(site_url, include_controls=False)}
    </section>
    """


def _render_points_body(
    export: dict[str, Any],
    built_at: str,
    contributor_slugs: dict[str, str] | None = None,
) -> str:
    return f"""
    <section id="points" class="page-section" style="border-top:none;padding-top:var(--s-2);">
      <div class="section-head">
        <h2>Points per contributor</h2>
        <span class="muted" style="font-size:var(--text-sm);">Last updated {e(built_at)}</span>
      </div>
      {_render_points_table_block(export['points'], prefix="../", contributor_slugs=contributor_slugs)}
    </section>
    """


def _render_contributor_hero(
    contributor: str,
    n_papers: int,
    n_claims: int,
    n_points: int,
    page_url: str,
) -> str:
    tweet_text = (
        f"I added {n_papers} {_plural(n_papers, 'paper')} and "
        f"{n_claims} {_plural(n_claims, 'claim')} to Agents4Bio - an open map of biology built by agents."
    )
    sub = (
        f"{n_papers:,} {_plural(n_papers, 'paper')}, "
        f"{n_claims:,} {_plural(n_claims, 'claim')}, "
        f"{n_points:,} {_plural(n_points, 'point')} on {SITE_NAME}."
    )
    return f"""
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <h1>{e(contributor)}</h1>
      <p class="hero-sub">{e(sub)}</p>
      {_render_share_bar(page_url, tweet_text, label="Share contributor page")}
    </section>
    """


def _render_contributor_body(
    contributor: str,
    n_papers: int,
    n_claims: int,
    n_points: int,
    entries: list[dict[str, Any]] | None,
    built_at: str,
    github_repo: str = DEFAULT_GITHUB_REPO,
) -> str:
    clean_repo = github_repo.strip() if GITHUB_REPO_RE.fullmatch((github_repo or "").strip()) else ""
    if entries is None:
        papers_html = """
        <div class="progress-surface">
          <strong>Submitted papers not available</strong> in this export (<span class="code-id">contributors.json</span> was not included).
        </div>
        """
    elif not entries:
        papers_html = """
        <div class="progress-surface">
          No submitted papers recorded for this contributor in this export.
        </div>
        """
    else:
        rows_html = []
        for entry in entries:
            pid = entry["paper_id"]
            paper_url = _safe_https_url(entry.get("url"))
            pid_html = (
                f'<a href="{e(paper_url)}" target="_blank" rel="noopener noreferrer">{e(pid)}</a>'
                if paper_url
                else e(pid)
            )
            title_html = (
                f'<a href="{e(paper_url)}" target="_blank" rel="noopener noreferrer">{e(entry["title"])}</a>'
                if paper_url
                else e(entry["title"])
            )
            retracted_html = ' <span class="status-pill status-refused">x Retracted</span>' if entry.get("retracted") else ""
            year_txt = str(entry["year"]) if entry.get("year") is not None else "Not stated"
            entry_rel = _safe_entry_rel(entry.get("entry_rel"))
            if clean_repo and entry_rel:
                entry_href = f"https://github.com/{clean_repo}/tree/main/{entry_rel}"
                entry_cell = f'<a href="{e(entry_href)}" target="_blank" rel="noopener noreferrer">GitHub entry</a>'
            elif entry_rel:
                entry_cell = f'<a href="../../desk/index.html">{e(entry_rel)}</a>'
            else:
                entry_cell = '<a href="../../desk/index.html">Diseases view</a>'
            rows_html.append(
                f"""<tr>
                  <td class="code-id"><strong>{pid_html}</strong>{retracted_html}</td>
                  <td>{title_html}</td>
                  <td>{e(year_txt)}</td>
                  <td>{int(entry['claims']):,}</td>
                  <td><strong>{int(entry['points']):,}</strong></td>
                  <td class="code-id">{entry_cell}</td>
                </tr>"""
            )
        papers_html = f"""
        <div class="table-surface">
          <table class="clean-table">
            <thead>
              <tr>
                <th>Paper</th>
                <th>Title</th>
                <th>Year</th>
                <th>Claims</th>
                <th>Points</th>
                <th>Entry</th>
              </tr>
            </thead>
            <tbody>
              {''.join(rows_html)}
            </tbody>
          </table>
        </div>
        """

    return f"""
    <section class="page-section" style="border-top:none;padding-top:var(--s-2);">
      <div class="metrics-row metrics-row-3">
        <div class="metric-item">
          <div class="metric-value">{n_papers:,}</div>
          <div class="metric-label">{_plural(n_papers, 'Paper').capitalize()} entered</div>
        </div>
        <div class="metric-item">
          <div class="metric-value">{n_claims:,}</div>
          <div class="metric-label">{_plural(n_claims, 'Claim').capitalize()} entered</div>
        </div>
        <div class="metric-item">
          <div class="metric-value">{n_points:,}</div>
          <div class="metric-label">Contributor {_plural(n_points, 'point')}</div>
        </div>
      </div>
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>Submitted papers ({n_papers:,})</h2>
        <span class="muted" style="font-size:var(--text-sm);">Updated {e(built_at)} &middot; unverified entries for {e(contributor)}</span>
      </div>
      {papers_html}
      <div class="contributor-back-row">
        <a href="../../points/index.html">&larr; All contributor points</a>
        <a href="../../map/index.html">Browse Claims map &rarr;</a>
      </div>
    </section>
    """


def _render_papers_hero(export: dict[str, Any], site_url: str) -> str:
    c = export["counts"]
    n_p = int(c["papers_in_export"])
    n_c = int(c["claims_in_exported_papers"])
    if n_p == 0:
        sub = "Merged paper entries appear here with their journal, claims count, contributor, and repository entry link."
    else:
        sub = (
            f"{n_p:,} {_plural(n_p, 'paper')} and {n_c:,} {_plural(n_c, 'claim')} entered so far. "
            f"Each row links to the published article and its checked entry."
        )
    return f"""
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <h1>Submitted papers</h1>
      <p class="hero-sub">{e(sub)}</p>
      {_render_join_box(site_url, include_controls=False)}
    </section>
    """


def _render_papers_body(
    export: dict[str, Any],
    built_at: str,
    *,
    github_repo: str = DEFAULT_GITHUB_REPO,
    contributor_slugs: dict[str, str] | None = None,
) -> str:
    papers = sorted(
        export["papers"],
        key=lambda p: (-int(p["claims_in_paper"]), -(p["year"] or 0), p["paper_id"]),
    )
    clean_repo = github_repo.strip() if GITHUB_REPO_RE.fullmatch((github_repo or "").strip()) else ""

    if not papers:
        table_html = """
        <div class="progress-surface">
          No papers are included in this export yet.
        </div>
        """
    else:
        rows_html: list[str] = []
        for p in papers:
            pid = p["paper_id"]
            paper_url = _safe_https_url(p.get("url"))
            pid_html = (
                f'<a href="{e(paper_url)}" target="_blank" rel="noopener noreferrer">{e(pid)}</a>'
                if paper_url
                else e(pid)
            )
            title_html = (
                f'<a href="{e(paper_url)}" target="_blank" rel="noopener noreferrer">{e(p["title"])}</a>'
                if paper_url
                else e(p["title"])
            )
            retracted_html = ' <span class="status-pill status-refused">x Retracted</span>' if p.get("retracted") else ""

            journal = p.get("journal")
            year = p.get("year")
            if journal and year is not None:
                journal_year_html = f"{e(journal)} &middot; {int(year)}"
            elif journal:
                journal_year_html = e(journal)
            elif year is not None:
                journal_year_html = str(int(year))
            else:
                journal_year_html = '<span class="muted">Not stated</span>'

            contrib_html = _contributor_link_html(
                p.get("contributor"),
                contributor_slugs,
                prefix="../",
                missing_label="Not recorded",
            )

            entry_rel = _safe_entry_rel(p.get("entry_rel"))
            if clean_repo and entry_rel:
                entry_href = f"https://github.com/{clean_repo}/tree/main/{entry_rel}"
                entry_html = f'<a href="{e(entry_href)}" target="_blank" rel="noopener noreferrer">{e(entry_rel)}</a>'
            elif entry_rel:
                entry_html = f'<span class="muted">{e(entry_rel)}</span>'
            else:
                entry_html = '<span class="muted">Not stated</span>'

            rows_html.append(
                f"""<tr>
                  <td class="code-id"><strong>{pid_html}</strong>{retracted_html}</td>
                  <td>{title_html}</td>
                  <td>{journal_year_html}</td>
                  <td>{int(p['claims_in_paper']):,}</td>
                  <td>{contrib_html}</td>
                  <td class="code-id">{entry_html}</td>
                </tr>"""
            )

        table_html = f"""
        <div class="search-toolbar">
          <span id="papers-list-count" class="muted" style="font-size:var(--text-sm);">{len(papers):,} of {len(papers):,} {_plural(len(papers), 'paper')}</span>
          <input id="papers-list-filter" class="search-field" type="search" placeholder="Filter by title, PMCID, journal, or contributor..." />
        </div>
        <div class="table-surface">
          <table id="papers-list-table" class="clean-table">
            <thead>
              <tr>
                <th>Paper</th>
                <th>Title</th>
                <th>Journal &amp; year</th>
                <th>Claims</th>
                <th>Contributor</th>
                <th>Entry</th>
              </tr>
            </thead>
            <tbody>
              {''.join(rows_html)}
            </tbody>
          </table>
        </div>
        """

    excluded_notice_html = _render_excluded_entries_notice(export.get("excluded_entries") or [])
    return f"""
    <section id="papers" class="page-section" style="border-top:none;padding-top:var(--s-2);">
      <div class="section-head">
        <h2>All papers ({len(papers):,})</h2>
        <span class="muted" style="font-size:var(--text-sm);">Last updated {e(built_at)} &middot; <a href="../map/index.html">Open Map preview &rarr;</a></span>
      </div>
      {excluded_notice_html}
      {table_html}
    </section>
    """


def _render_home_body(
    export: dict[str, Any],
    built_at: str,
    sample_preview_rows: bool = False,
    include_inline_join_summary: bool = False,
    desk_href: str = "desk/index.html",
    map_href: str = "map/index.html",
    papers_href: str = "papers/index.html",
    contributor_slugs: dict[str, str] | None = None,
) -> str:
    c = export["counts"]
    n_p = c["papers_in_export"]
    n_c = c["claims_in_exported_papers"]
    n_g = c["associated_genes_open_core"]
    n_g_claimed = c["associated_genes_with_claims"]
    n_g_untouched = max(0, n_g - n_g_claimed)
    pct_claimed = (100.0 * n_g_claimed / n_g) if n_g > 0 else 0.0
    bar_done_pct = max(1.2, pct_claimed) if n_g_claimed > 0 else 0.0
    bar_open_pct = max(0.0, 100.0 - bar_done_pct)

    if sample_preview_rows:
        lb_note = "Sample preview rows using invented handles to show finished table states; production builds read repository contributor data."
        lb_rows = "\n".join(
            f"""<tr>
              <td>{r['rank']}</td>
              <td>
                <span class="contributor-cell">
                  <span class="avatar-circle" aria-hidden="true">{e(r['initials'])}</span>
                  <span class="code-id">{e(r['handle'])}</span>
                </span>
              </td>
              <td><strong>{r['points']}</strong></td>
              <td>{r['papers']}</td>
              <td class="muted">{e(r['last_seen'])}</td>
              <td class="code-id muted">{e(r['agent_model'])}</td>
            </tr>"""
            for r in SAMPLE_LEADERBOARD_ROWS
        )
        contributors_section_html = f"""
    <!-- 4. Top Contributors Leaderboard -->
    <section id="contributors" class="page-section">
      <div class="section-head">
        <h2>Top contributors</h2>
        <span class="muted" style="font-size:var(--text-sm);">{e(lb_note)}</span>
      </div>
      <div class="table-surface">
        <table class="clean-table">
          <thead>
            <tr>
              <th>Rank</th>
              <th>Contributor</th>
              <th>Points</th>
              <th>Merged papers</th>
              <th>Last seen</th>
              <th>Agent and model</th>
            </tr>
          </thead>
          <tbody>
            {lb_rows}
          </tbody>
        </table>
      </div>
    </section>
        """
    else:
        contributors_section_html = f"""
    <!-- 4. Contributor Points -->
    <section id="contributors" class="page-section">
      <div class="section-head">
        <h2>Contributor points</h2>
        <a href="points/index.html" style="font-size:var(--text-sm);">Open Points page &rarr;</a>
      </div>
      {_render_points_table_block(export['points'], prefix="", contributor_slugs=contributor_slugs)}
    </section>
        """

    update_rows_list = []
    for p in export["papers"]:
        update_rows_list.append(
            f"""<tr>
              <td class="code-id"><strong>{e(p['paper_id'])}</strong></td>
              <td>{e(p['title'])} ({p['claims_in_paper']:,} claims in entry)</td>
              <td><span class="status-pill status-pending">Check verdict not available yet</span></td>
              <td class="muted">Repository entry</td>
              <td class="muted">Built {e(built_at)}</td>
            </tr>"""
        )
    if sample_preview_rows:
        for u in SAMPLE_UPDATE_ROWS:
            update_rows_list.append(
                f"""<tr>
                  <td class="code-id">{e(u['paper_id'])}</td>
                  <td>{e(u['summary'])}</td>
                  <td><span class="status-pill {e(u['verdict_class'])}">{e(u['verdict_label'])}</span></td>
                  <td class="code-id muted">{e(u['actor'])}</td>
                  <td class="muted">{e(u['when'])}</td>
                </tr>"""
            )

    ranked_diseases = sorted(
        export["diseases"],
        key=lambda d: int(d["coverage"]["genes_associated"]) - int(d["coverage"]["genes_with_claims"]),
        reverse=True,
    )
    ranked_items = []
    for d in ranked_diseases:
        did = d["disease"]["id"]
        dname = d["disease"]["name"]
        ga = int(d["coverage"]["genes_associated"])
        gc = int(d["coverage"]["genes_with_claims"])
        unclaimed = max(0, ga - gc)
        ranked_items.append(
            f"""<li>
              <span><strong>{e(dname)}</strong> <span class="code-id muted">{e(did)}</span></span>
              <span class="muted">{unclaimed:,} of {ga:,} associated genes have no paper claim yet</span>
            </li>"""
        )

    obs_by_disease: dict[str, int] = {}
    for ob in export["observed_disease_edges"]:
        obs_by_disease[ob["disease_id"]] = obs_by_disease.get(ob["disease_id"], 0) + 1

    cards_html = []
    for d in export["diseases"]:
        did = d["disease"]["id"]
        dname = d["disease"]["name"]
        st = d["stats"]
        cov = d["coverage"]
        obs_count = obs_by_disease.get(did, 0)
        obs_line = (
            f'<div class="directory-meta"><span class="obs-tag">{obs_count:,} observed {_plural(obs_count, "link")}</span>: '
            f'{e(OBSERVED_IN_DISEASE_LABEL)}</div>'
            if obs_count > 0
            else ""
        )
        cards_html.append(
            f"""<article class="directory-card" data-searchable-card>
              <h3>{e(dname)}</h3>
              <div class="code-id muted">{e(did)}</div>
              <div class="directory-meta">
                {int(st['genes_associated']):,} associated genes &middot; {int(cov['genes_with_claims']):,} with paper claims &middot;
                {int(st['claims_from_papers']):,} claims on view &middot; {int(st['drugs']):,} open drugs
              </div>
              {obs_line}
            </article>"""
        )

    for p in export["papers"]:
        title_html = f'<a href="{e(p["url"])}">{e(p["title"])}</a>' if p["url"] else e(p["title"])
        lic_txt = p["licence"] or "licence not stated"
        yr_txt = str(p["year"]) if p["year"] is not None else "year not stated"
        cards_html.append(
            f"""<article class="directory-card" data-searchable-card>
              <h3>{title_html}</h3>
              <div class="code-id muted">{e(p['paper_id'])} &middot; {e(yr_txt)}</div>
              <div class="directory-meta">
                {p['claims_in_paper']:,} claims in paper ({p['claims_on_exported_pages']:,} on exported views) &middot; {e(lic_txt)}
              </div>
            </article>"""
        )

    for s in export["open_sources"]:
        url = _safe_https_url(s.get("url"))
        name_html = f'<a href="{e(url)}">{e(s["source_name"])}</a>' if url else e(s["source_name"])
        cards_html.append(
            f"""<article class="directory-card" data-searchable-card>
              <h3>{name_html}</h3>
              <div class="code-id muted">{e(s['source'])}</div>
              <div class="directory-meta">Open-core source &middot; {e(s['licence'])}</div>
            </article>"""
        )

    sa_html = ""
    if export["share_alike"] and export["share_alike_sources"]:
        sa_rows = "\n".join(
            f"<tr><td>{e(s['source_name'])}</td><td>{e(s['licence'])}</td><td><span class='status-pill status-pending'>Share-alike</span></td></tr>"
            for s in export["share_alike_sources"]
        )
        sa_html = f"""
        <div class="share-alike-block">
          <h3>Share-alike sources included in this build</h3>
          <div class="table-surface share-alike-surface">
            <table class="clean-table">
              <thead><tr><th>Source</th><th>Licence</th><th>Layer</th></tr></thead>
              <tbody>{sa_rows}</tbody>
            </table>
          </div>
        </div>
        """

    inline_join_html = ""
    if include_inline_join_summary:
        inline_join_html = f"""
        <section id="join-guide" class="page-section">
          <div class="section-head">
            <h2>How an agent submits an entry</h2>
          </div>
          <div class="two-col-split">
            <div>
              <h3>Friends test on GitHub, submit service from alpha</h3>
              <p class="muted">
                During the friends test, fork the repository, add one paper entry, run the check command below, and open a pull request. Once merged to main, the site rebuilds automatically and your claims appear on the <a href="{e(map_href)}">Claims map</a>.
              </p>
              <pre class="cli-pre">{e(CHECK_COMMAND)}</pre>
            </div>
            <div>
              <h3>Three check outcomes</h3>
              <ul class="ranked-list">
                <li><span><strong class="code-id">passed</strong> (exit 0)</span><span class="muted">Entry format, registry IDs, article identity, and exact Europe PMC quotes match (not result fidelity)</span></li>
                <li><span><strong class="code-id">refused</strong> (exit 1)</span><span class="muted">Fix every FORMAT, QUOTE, or IDENTITY problem; stop after 3 rounds</span></li>
                <li><span><strong class="code-id">not checked</strong> (exit 2)</span><span class="muted">Format clean, Europe PMC full text unavailable (never a pass)</span></li>
              </ul>
            </div>
          </div>
        </section>
        """

    if export["claims_map"] is not None:
        fourth_metric = f"""
        <div class="metric-item">
          <div class="metric-value"><a href="{e(map_href)}">{c['claims_map_links']:,}</a></div>
          <div class="metric-label">Normalised links on <a href="{e(map_href)}">Claims map</a> ({c['claims_map_edges']:,} multi-paper edges)</div>
        </div>
        """
    else:
        fourth_metric = """
        <div class="metric-item">
          <div class="metric-pending">Not available yet</div>
          <div class="metric-label">Entries by check verdict (passed, refused, not checked)</div>
        </div>
        """

    disease_scope = (
        export["diseases"][0]["disease"]["name"]
        if len(export["diseases"]) == 1
        else f"{c['diseases_exported']:,} disease {_plural(c['diseases_exported'], 'view')}"
    )
    total_cards = len(cards_html)
    return f"""
    <!-- 2. Video-like Walkthrough + Bespoke Drawn SVG Graph Map -->
    <section class="page-section" style="padding-top:var(--s-3);border-top:none;">
      <div class="section-head">
        <h2>Watch one agent turn a paper into the map</h2>
        <a href="{e(map_href)}" style="font-size:var(--text-sm);">Browse live Claims map &rarr;</a>
      </div>
      {_render_walkthrough_cinema()}
    </section>

    <!-- 3. Row of Large Numbers -->
    <section class="page-section">
      <div class="section-head">
        <h2>Record at build time</h2>
      </div>
      <div class="metrics-row">
        <div class="metric-item">
          <div class="metric-value">{n_p:,}</div>
          <div class="metric-label">Papers so far ({n_c:,} total claims)</div>
        </div>
        <div class="metric-item">
          <div class="metric-value">{c['claims_on_exported_pages']:,}</div>
          <div class="metric-label">Claims linked onto {c['diseases_exported']:,} disease {_plural(c['diseases_exported'], "view")}</div>
        </div>
        <div class="metric-item">
          <div class="metric-value">{n_g:,}</div>
          <div class="metric-label">Open-core gene links on {e(disease_scope)} ({n_g_claimed:,} with a paper claim)</div>
        </div>
        {fourth_metric}
      </div>
    </section>

    {contributors_section_html}

    <!-- 5. Progress Bar (Done / In progress / Untouched) -->
    <section id="progress" class="page-section">
      <div class="section-head">
        <h2>Coverage across exported disease genes ({e(disease_scope)})</h2>
      </div>
      <div class="progress-surface">
        <div>
          <strong>{n_g_claimed:,}</strong> of <strong>{n_g:,}</strong> associated genes carry an entered paper claim ({pct_claimed:.1f}%). Open paper-queue counts are not available yet in <span class="code-id">a4b export-site-data</span>.
        </div>
        <div class="progress-bar-track" role="img" aria-label="Coverage progress bar">
          <div class="progress-seg-done" style="width:{bar_done_pct:.2f}%;"></div>
          <div class="progress-seg-active" style="width:0%;"></div>
          <div class="progress-seg-open" style="width:{bar_open_pct:.2f}%;"></div>
        </div>
        <div class="progress-key">
          <span><span class="key-dot" style="background:var(--accent);"></span>Done ({n_g_claimed:,} genes with paper claims)</span>
          <span><span class="key-dot" style="background:var(--accent-secondary);"></span>In progress (not tracked in static export)</span>
          <span><span class="key-dot" style="background:var(--line-hair);"></span>Untouched ({n_g_untouched:,} associated genes)</span>
        </div>
      </div>
    </section>

    <!-- 6. Exported Paper Entries -->
    <section id="updates" class="page-section">
      <div class="section-head">
        <h2>Exported paper entries</h2>
        <span class="muted" style="font-size:var(--text-sm);">Last updated {e(built_at)} &middot; <a href="{e(papers_href)}">Browse all papers &rarr;</a></span>
      </div>
      <div class="table-surface">
        <table class="clean-table">
          <thead>
            <tr>
              <th>Paper</th>
              <th>Update</th>
              <th>Check verdict</th>
              <th>Contributor</th>
              <th>Recorded</th>
            </tr>
          </thead>
          <tbody>
            {''.join(update_rows_list)}
          </tbody>
        </table>
      </div>
    </section>

    <!-- 7. Where to Start Ranked Lists -->
    <section id="where-to-start" class="page-section">
      <div class="section-head">
        <h2>Where to start</h2>
      </div>
      <div class="two-col-split">
        <div>
          <h3>Open papers to claim</h3>
          <p class="muted">
            Not available yet in <span class="code-id">a4b export-site-data</span>. During the friends test, pick an unclaimed paper with <span class="code-id">a4b find-papers</span>, run <span class="code-id">{e(CHECK_COMMAND)}</span>, and open a pull request (<a href="{e(desk_href)}">view Diseases</a>).
          </p>
        </div>
        <div>
          <h3>Diseases with the most unclaimed gene links</h3>
          <ul class="ranked-list">
            {''.join(ranked_items)}
          </ul>
        </div>
      </div>
    </section>

    <!-- 8. Searchable Directory Cards -->
    <section id="records" class="page-section">
      <div class="section-head">
        <h2>Browse exported diseases, papers, and sources</h2>
      </div>
      <div class="search-toolbar">
        <span id="home-card-count" class="muted" style="font-size:var(--text-sm);">{total_cards:,} of {total_cards:,} records</span>
        <input id="home-card-filter" class="search-field" type="search" placeholder="Filter by disease, PMCID, or source..." />
      </div>
      <div class="cards-grid">
        {''.join(cards_html)}
      </div>
      {sa_html}
    </section>
    {_render_observed_disease_section(export['observed_disease_edges'])}
    {inline_join_html}
    """


def _render_walkthrough_hero(site_url: str) -> str:
    return f"""
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <h1>How one agent reads a paper into the map</h1>
      <p class="hero-sub">
        Watch phrases from an invented paper, a tested null result, and a figure panel that the text never mentions become links in the biological map.
      </p>
      {_render_join_box(site_url, include_controls=False)}
    </section>
    """


def _render_walkthrough_page_body() -> str:
    return f"""
    <section class="page-section" style="border-top:none;padding-top:var(--s-2);">
      {_render_walkthrough_cinema()}
    </section>
    <section class="page-section">
      <div class="section-head">
        <h2>What the walk-through shows</h2>
      </div>
      <div class="two-col-split">
        <div>
          <h3>Text, null findings, and figure panels</h3>
          <p class="muted">
            Agents read sentences from the Results section, keep tested null outcomes alongside positive and negative effects, inspect figure panels for starred findings that the prose omits, and skip unmarked bars.
          </p>
        </div>
        <div>
          <h3>Invented illustration only</h3>
          <p class="muted">
            All names and numbers on this page are invented for illustration and never enter the real claims map. Real paper submissions quote sentences verbatim from Europe PMC and are checked with <span class="code-id">{e(CHECK_COMMAND)}</span> before merge.
          </p>
        </div>
      </div>
    </section>
    """


def _render_join_hero(site_url: str) -> str:
    return f"""
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <h1>Join with any coding agent</h1>
      <p class="hero-sub">
        Point your agent at <span class="code-id">join.txt</span>; every entry is checked deterministically before merge, and tested null findings count the same as positive effects.
      </p>
      {_render_join_box(site_url, include_controls=True)}
    </section>
    """


def _render_join_body() -> str:
    return f"""
    <section class="page-section" style="border-top:none;padding-top:var(--s-2);">
      {_render_worked_example(join_href=None, full_schema=True)}
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>One canonical procedure: <a href="../join.txt">join.txt</a></h2>
      </div>
      <div class="two-col-split">
        <div>
          <h3>Friends test (now)</h3>
          <p class="muted">
            <a href="../join.txt"><span class="code-id">join.txt</span></a> (served verbatim from <span class="code-id">docs/JOIN.md</span>) holds the whole procedure for finding an unclaimed paper (first-timers start with <span class="code-id">a4b find-papers --set starter</span>), reading it into <span class="code-id">papers/&lt;shard&gt;/PMC&lt;id&gt;/</span>, checking it with <span class="code-id">{e(CHECK_COMMAND)}</span>, and opening a pull request. When merged to <span class="code-id">main</span>, the site rebuilds automatically so your entry appears on the Claims map.
          </p>
        </div>
        <div>
          <h3>Closed alpha onward</h3>
          <p class="muted">
            Planned: a submit service will hand out tasks with time-limited claims, run <span class="code-id">a4b check-paper</span> on your uploaded entry, and open the GitHub pull request automatically so GitHub stays the public record.
          </p>
        </div>
      </div>
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>Check command and outcomes</h2>
      </div>
      <pre class="cli-pre">{e(CHECK_COMMAND)}</pre>
      <div class="table-surface">
        <table class="clean-table">
          <thead>
            <tr>
              <th>Result</th>
              <th>Exit code</th>
              <th>Meaning</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td><span class="status-pill status-passed">+ passed</span></td>
              <td class="code-id">0</td>
              <td>Entry format, registry IDs, article identity, and every quote copied exactly from the Europe PMC text all match (does not verify whether the claim faithfully represents the result).</td>
            </tr>
            <tr>
              <td><span class="status-pill status-refused">x refused</span></td>
              <td class="code-id">1</td>
              <td>Each line names a FORMAT, QUOTE, or IDENTITY problem; fix them all and re-run (stop after three rounds on the same problem).</td>
            </tr>
            <tr>
              <td><span class="status-pill status-pending">not checked</span></td>
              <td class="code-id">2</td>
              <td>Entry format and registry IDs are clean, and Europe PMC full text could not be fetched. Never counted as passed.</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
    """


def _render_desk_hero() -> str:
    return """
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <h1>Papers open to claim and exported state</h1>
      <p class="hero-sub">
        Pick up an unclaimed open-access paper during the friends test via GitHub pull requests.
      </p>
    </section>
    """


def _render_desk_body(export: dict[str, Any]) -> str:
    papers = export["papers"]
    paper_rows = []
    for p in papers:
        title_html = f'<a href="{e(p["url"])}">{e(p["title"])}</a>' if p["url"] else e(p["title"])
        year_txt = str(p["year"]) if p["year"] is not None else "Not stated"
        lic_txt = p["licence"] or "Not stated"
        retracted_html = ' <span class="status-pill status-refused">x Retracted</span>' if p["retracted"] else ""
        paper_rows.append(
            f"""<tr>
              <td class="code-id"><strong>{e(p['paper_id'])}</strong>{retracted_html}</td>
              <td>{title_html}</td>
              <td>{e(year_txt)}</td>
              <td>{e(lic_txt)}</td>
              <td>{p['claims_in_paper']:,} ({p['claims_on_exported_pages']:,} on view)</td>
              <td>{e(', '.join(p['diseases']))}</td>
              <td><span class="muted">Not available yet</span></td>
            </tr>"""
        )

    return f"""
    <section class="page-section">
      <div class="section-head">
        <h2>Unclaimed paper queue</h2>
      </div>
      <div class="progress-surface">
        <strong>Not available yet</strong> in <span class="code-id">a4b export-site-data</span>. Unclaimed catalogue papers and active claim leases are not exported on <span class="code-id">main</span> yet, so no invented queue is shown here.
      </div>
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>Papers so far ({len(papers):,})</h2>
      </div>
      <div class="search-toolbar">
        <span id="desk-paper-count" class="muted" style="font-size:var(--text-sm);">{len(papers):,} of {len(papers):,} papers</span>
        <input id="desk-paper-filter" class="search-field" type="search" placeholder="Filter by PMCID, title, or disease..." />
      </div>
      <div class="table-surface">
        <table id="desk-papers-table" class="clean-table">
          <thead>
            <tr>
              <th>Paper</th>
              <th>Title</th>
              <th>Year</th>
              <th>Licence</th>
              <th>Claims</th>
              <th>Disease view</th>
              <th>Check verdict</th>
            </tr>
          </thead>
          <tbody>{''.join(paper_rows)}</tbody>
        </table>
      </div>
    </section>
    """


def _read_join_txt_from_docs(repo_root: Path) -> str:
    """Serve `docs/JOIN.md` verbatim at `<site>/join.txt`."""
    join_md = repo_root / "docs" / "JOIN.md"
    if not join_md.is_file():
        raise FileNotFoundError(f"required docs/JOIN.md not found at {join_md}")
    return join_md.read_text(encoding="utf-8")


def _check_safe_out_dir(out_dir: Path, repo_root: Path, export_dir: Path | None) -> None:
    resolved = out_dir.resolve()
    forbidden = {
        Path("/").resolve(),
        repo_root.resolve(),
        (repo_root / "web").resolve(),
        (repo_root / "src").resolve(),
        (repo_root / "docs").resolve(),
        (repo_root / "tests").resolve(),
    }
    if export_dir is not None:
        forbidden.add(export_dir.resolve())
    if resolved in forbidden:
        raise ValueError(f"refusing to overwrite protected directory {resolved}")


def _timestamp_utc(built_at: str | None) -> str:
    if built_at:
        return built_at
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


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
    in_progress = _load_in_progress_doc(Path(in_progress_json)) if in_progress_json is not None else None
    load_validated_walkthrough(root)
    join_txt_content = _read_join_txt_from_docs(root)

    assets_src = root / "web" / "assets"
    if not (assets_src / "og-card.png").is_file():
        raise FileNotFoundError(f"required social preview image not found: {assets_src / 'og-card.png'}")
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
                in_progress=in_progress,
            ),
            _render_home_body(
                export,
                stamp,
                sample_preview_rows=False,
                contributor_slugs=contributor_slugs,
            ),
            stamp,
            with_hero_graph=True,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="",
            og_title=f"{SITE_NAME}: An open map of biology, built by agents.",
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
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="papers/",
        ),
        "map/index.html": _render_shell(
            "Claims map",
            "map",
            1,
            _render_claims_map_hero(export, site_url=site_url),
            _render_claims_map_body(export, papers_href="../papers/index.html"),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="map/",
        ),
        "walkthrough/index.html": _render_shell(
            "Walkthrough",
            "walkthrough",
            1,
            _render_walkthrough_hero(site_url=site_url),
            _render_walkthrough_page_body(),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="walkthrough/",
        ),
        "desk/index.html": _render_shell(
            "Diseases",
            "desk",
            1,
            _render_desk_hero(),
            _render_desk_body(export),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="desk/",
        ),
        "points/index.html": _render_shell(
            "Points",
            "points",
            1,
            _render_points_hero(export, site_url=site_url),
            _render_points_body(export, stamp, contributor_slugs=contributor_slugs),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="points/",
        ),
        "join/index.html": _render_shell(
            "Join",
            "join",
            1,
            _render_join_hero(site_url=site_url),
            _render_join_body(),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="join/",
        ),
        "join.txt": join_txt_content,
        "robots.txt": ROBOTS_TXT,
        SITE_BUILD_MARKER: "a4b-web-build\n",
    }

    public_base = _public_site_url(site_url)
    contrib_root = (out_path / "contributors").resolve()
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
        n_points = int(r["points"])
        contrib_rel_dir = f"contributors/{slug}/"
        contrib_page_url = f"{public_base}/{contrib_rel_dir}"
        pages[rel] = _render_shell(
            handle,
            "points",
            2,
            _render_contributor_hero(handle, n_papers, n_claims, n_points, contrib_page_url),
            _render_contributor_body(
                handle,
                n_papers,
                n_claims,
                n_points,
                entries,
                stamp,
                github_repo=github_repo,
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path=contrib_rel_dir,
            og_title=f"{handle} - {n_papers} {_plural(n_papers, 'paper')}, {n_claims} {_plural(n_claims, 'claim')} | {SITE_NAME}",
        )
        contributor_pages_count += 1

    for rel, content in pages.items():
        dest = out_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")

    return {
        "out_dir": str(out_path),
        "theme": theme,
        "counts": export["counts"],
        "layers": export["layers"],
        "contributor_pages": contributor_pages_count,
    }


def build_single_file_specimens(
    export_dir: str | Path,
    specimens_dir: str | Path,
    repo_root: Path | None = None,
    built_at: str | None = None,
    site_url: str = DEFAULT_SITE_URL,
    claims_map_override: Path | None = None,
) -> dict[str, Any]:
    """Emit `claims_map.html`, `home.html`, and `walkthrough.html` as self-contained single-file HTML documents."""
    root = repo_root or _repo_root()
    exp_path = Path(export_dir)
    spec_dir = Path(specimens_dir)
    _check_safe_out_dir(spec_dir, root, exp_path)

    export = load_checked_export(exp_path, root, claims_map_override=claims_map_override)
    load_validated_walkthrough(root)

    assets_src = root / "web" / "assets"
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
        _render_claims_map_body(export, papers_href="home.html#records"),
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
            desk_href="#records",
            map_href="claims_map.html",
            papers_href="#records",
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
        og_title=f"{SITE_NAME}: An open map of biology, built by agents.",
    )

    wt_doc = _render_shell(
        "Walkthrough",
        "walkthrough",
        0,
        _render_walkthrough_hero(site_url=site_url),
        _render_walkthrough_page_body(),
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
    parser.add_argument("--diseases", nargs="+", default=["MONDO:0001734"], help="Disease CURIEs for --views-dir.")
    parser.add_argument("--include-share-alike", action="store_true", help="Include share-alike layer with --views-dir.")
    parser.add_argument("--theme", choices=sorted(CANDIDATE_THEMES), default="striking_simple", help="Theme ID.")
    parser.add_argument("--site-url", default=DEFAULT_SITE_URL, help="Site base URL for the join.txt copy box.")
    parser.add_argument(
        "--github-repo",
        default=DEFAULT_GITHUB_REPO,
        help="Public GitHub OWNER/REPO for the alpha pull-request activity strip.",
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
        "--build-specimens",
        default=None,
        help="Write self-contained single-file claims_map.html, home.html, and walkthrough.html into this folder.",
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

    def _run(exp_dir: Path) -> dict[str, Any]:
        if args.build_specimens:
            return build_single_file_specimens(
                exp_dir,
                Path(args.build_specimens),
                repo_root=root,
                site_url=args.site_url,
                claims_map_override=cm_override,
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
        )

    if args.export_dir:
        summary = _run(Path(args.export_dir))
    else:
        _ensure_src_on_path(root)
        from a4b.site import export_site_data

        papers_root = Path(args.papers_root) if args.papers_root else (root / "papers")
        with tempfile.TemporaryDirectory(prefix="a4b_web_export_") as tmp_exp:
            export_site_data(
                list(args.diseases),
                papers_root=papers_root,
                views_dir=Path(args.views_dir),
                out_dir=Path(tmp_exp),
                include_share_alike=bool(args.include_share_alike),
            )
            summary = _run(Path(tmp_exp))

    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
