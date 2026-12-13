"""KAN-322: 50+ paper curated quests in quests.yaml and website feature-discoverability across /quests/, /about/, /points/, /join/, and /map/."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys
from typing import Any

from jsonschema import Draft202012Validator
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from a4b.quests import load_quests, summarize_quests  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
from conftest import write_paper_entry  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE  # noqa: E402
import web.build as web_build  # noqa: E402

QUESTS_YAML = REPO_ROOT / "src" / "a4b" / "quests.yaml"
SITE_SCHEMA = REPO_ROOT / "src" / "a4b" / "site_export.schema.json"
JOIN_MD = REPO_ROOT / "docs" / "JOIN.md"

pytestmark = pytest.mark.usefixtures("no_network")


def test_flagship_50plus_quests_in_real_manifest_and_schema(tmp_path: Path) -> None:
    loaded = load_quests(QUESTS_YAML)
    by_slug = {q["slug"]: q for q in loaded}

    # Existing quests remain intact
    assert by_slug["mtor-nutrient-sensing"]["goal_count"] == 6
    assert by_slug["mtor-nutrient-sensing"]["status"] == "active"
    assert by_slug["tsc-complex-foundations"]["goal_count"] == 5
    assert by_slug["tsc-complex-foundations"]["status"] == "completed"

    # At least 2-3 flagship 50+ paper active quests with unique non-overlapping PMCIDs
    flagship_slugs = (
        "cellular-senescence-sasp",
        "alzheimers-microglia-neuroinflammation",
        "mitochondrial-dysfunction-uprmt",
    )
    existing_papers = {p.name for p in (REPO_ROOT / "papers").glob("PMC*/PMC*")}
    prior_quest_pmcids = {
        pid for slug in ("mtor-nutrient-sensing", "tsc-complex-foundations") for pid in by_slug[slug]["pmcids"]
    }
    seen_flagship_pmcids: set[str] = set()

    for slug in flagship_slugs:
        assert slug in by_slug, f"missing flagship quest {slug!r}"
        q = by_slug[slug]
        assert q["status"] == "active"
        assert q["goal_count"] >= 50
        assert len(q["pmcids"]) >= q["goal_count"]
        assert isinstance(q.get("query"), str) and q["query"].strip()
        q_set = set(q["pmcids"])
        assert len(q_set) == len(q["pmcids"])
        assert not (q_set & existing_papers), f"{slug} overlaps existing papers/: {sorted(q_set & existing_papers)}"
        assert not (q_set & prior_quest_pmcids), f"{slug} overlaps prior quests"
        assert not (q_set & seen_flagship_pmcids), f"{slug} overlaps another flagship quest"
        seen_flagship_pmcids.update(q_set)
    assert "PMC13655142" not in by_slug["cellular-senescence-sasp"]["pmcids"]

    # Full real manifest summarizes and validates cleanly against site_export.schema.json
    summary = summarize_quests(loaded, papers_by_id={})
    validated = web_build._validate_quests_doc(summary, REPO_ROOT, "real quests.yaml")
    schema_raw = json.loads(SITE_SCHEMA.read_text(encoding="utf-8"))
    sub = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": schema_raw["$defs"],
        "$ref": "#/$defs/questsSummary",
    }
    assert list(Draft202012Validator(sub).iter_errors(validated)) == []
    assert validated["counts"]["total"] >= 5
    assert validated["counts"]["active"] >= 4
    assert validated["counts"]["completed"] >= 1


def test_flagship_quests_no_overlap_with_local_public_snapshot() -> None:
    snap_papers_dir = next(
        (
            candidate
            for candidate in (
                REPO_ROOT.parent / "public_snapshot" / "papers",
                REPO_ROOT.parent.parent / "public_snapshot" / "papers",
            )
            if candidate.is_dir()
        ),
        None,
    )
    if snap_papers_dir is None:
        pytest.skip("local public_snapshot/papers checkout not present")
    snapshot_papers = {p.name for p in snap_papers_dir.glob("PMC*/PMC*") if p.is_dir()}
    assert snapshot_papers
    by_slug = {q["slug"]: q for q in load_quests(QUESTS_YAML)}
    for slug in (
        "cellular-senescence-sasp",
        "alzheimers-microglia-neuroinflammation",
        "mitochondrial-dysfunction-uprmt",
    ):
        overlap = sorted(set(by_slug[slug]["pmcids"]) & snapshot_papers)
        assert not overlap, f"{slug} overlaps public_snapshot/papers/: {overlap}"


def test_website_feature_discoverability_across_pages(
    tmp_path: Path, views_dir: Path, synth_reg: Registry
) -> None:
    assert len(JOIN_MD.read_bytes()) < 25_000

    papers_root = tmp_path / "papers"
    write_paper_entry(
        papers_root,
        "PMC9932201",
        schema_version="0.4",
        contributor="fake_alice",
        title="Synthetic discoverability paper",
        n_claims=2,
        disease_id=SYNTH_DISEASE,
        disease_label="synthetic fixture condition A",
    )
    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "dist"
    export_site_data([SYNTH_DISEASE], papers_root, views_dir, exp_dir, reg=synth_reg)
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-12 12:00 UTC",
        site_url="https://agents4bio.com",
        github_repo="Harlan144/Agents4Bio",
        papers_root=papers_root,
    )

    pages: dict[str, str] = {}
    for rel in (
        "index.html",
        "quests/index.html",
        "map/index.html",
        "about/index.html",
        "points/index.html",
        "join/index.html",
    ):
        html_txt = (site_dir / rel).read_text(encoding="utf-8")
        pages[rel] = html_txt
        # Every relative link on audited pages must resolve cleanly
        for attr_val in re.findall(r'(?:src|href)="([^"]+)"', html_txt):
            if not attr_val.startswith(("https://", "mailto:")):
                clean_rel = attr_val.split("#", 1)[0].split("?", 1)[0]
                if clean_rel:
                    assert ((site_dir / rel).parent / clean_rel).resolve().is_file(), f"broken {attr_val!r} in {rel}"
        # Visitor-facing copy never uses internal "seed" wording
        visible = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html_txt, flags=re.S)
        assert re.search(r"\bseed\b", visible, re.IGNORECASE) is None, f"unexpected 'seed' in {rel}"

    # 1. Home page quest card surfaces both find-papers --quest and next --quest
    home_html = pages["index.html"]
    assert "data-home-quest-card" in home_html
    assert "a4b find-papers --quest " in home_html
    assert "a4b next --quest " in home_html
    assert 'href="quests/index.html"' in home_html

    # 2. /quests/ explains 50+ paper quests, flagship quests, CLI commands, and Completed-by walls
    quests_html = pages["quests/index.html"]
    assert 'id="quest-guide"' in quests_html
    assert "How Missions &amp; Quests work" in quests_html
    assert "50+" in quests_html
    assert "a4b find-papers --quest" in quests_html
    assert "a4b next --quest" in quests_html
    assert "Completed by" in quests_html
    for slug in (
        "mtor-nutrient-sensing",
        "tsc-complex-foundations",
        "cellular-senescence-sasp",
        "alzheimers-microglia-neuroinflammation",
        "mitochondrial-dysfunction-uprmt",
    ):
        assert f'data-quest-slug="{slug}"' in quests_html

    # 3. /map/ surfaces two-paper edge promotion & independence rules (without forbidden phrase)
    map_html = pages["map/index.html"]
    assert 'id="cross-paper-independence"' in map_html
    assert "How claims combine across independent papers" in map_html
    assert "different named datasets or different paper IDs with no shared accession" in map_html
    assert "one paper plus its own recomputed dataset counts as one source" in map_html
    assert "dataset-independent" not in map_html

    # 4. /about/ surfaces cross-paper edges, paywalled confirmations, blind second pass, quests, and term proposals
    about_html = pages["about/index.html"]
    about_main = about_html.split("<main", 1)[1].split("</main>", 1)[0]
    assert 'id="platform-capabilities"' in about_html
    assert "../map/index.html#cross-paper-independence" in about_html
    assert "../quests/index.html" in about_html
    for token in (
        "Two-paper cross-paper edges",
        "a4b confirm-sample",
        "a4b confirm-template",
        "a4b confirm-claim",
        "a4b check-confirmation",
        "confirmations/&lt;login&gt;.yaml",
        "a4b blind-pass",
        "blind_passes/&lt;login&gt;.yaml",
        "claims_missed / claims_total_union",
        "a4b suggest-term --from-paper",
        "a4b next --quest",
    ):
        assert token in about_html, f"missing {token!r} in /about/"
    assert "&mdash;" not in about_main
    assert "\u2014" not in about_main
    assert " -- " not in about_main
    assert 'href="../desk/index.html"' not in about_main

    # 5. /points/ surfaces Route B/C dataset specs, sample-sheet audits, blind second pass, and quests
    points_html = pages["points/index.html"]
    assert 'id="verification-and-audits"' in points_html
    assert "Each paper entry counts for" in points_html
    for token in (
        "dataset_spec.yaml",
        "Route C",
        "datasets.txt",
        "samples.tsv",
        "sample_sheet_audits/&lt;login&gt;.yaml",
        "a4b blind-pass",
        "blind_passes/&lt;login&gt;.yaml",
        'href="../quests/index.html"',
    ):
        assert token in points_html, f"missing {token!r} in /points/"

    # 6. /join/ surfaces quests, sentence-ID grounding, term proposals, paywalled confirmations, and Route B/C datasets
    join_html = pages["join/index.html"]
    assert 'id="contributor-workflows"' in join_html
    for token in (
        'href="../quests/index.html"',
        "a4b next --quest",
        "a4b ground-claims",
        "[S42]",
        "sentence_ids: [42]",
        "a4b suggest-term --from-paper",
        "a4b confirm-sample",
        "a4b confirm-template",
        "a4b confirm-claim",
        "a4b check-confirmation",
        "confirmations/&lt;login&gt;.yaml",
        "dataset_spec.yaml",
        "datasets.txt",
        "samples.tsv",
        "sample_sheet_audits/&lt;login&gt;.yaml",
    ):
        assert token in join_html, f"missing {token!r} in /join/"
