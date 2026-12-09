"""KAN-229: Depth badges, grouped models/agents, 1M milestone ladder, SVG timeline, ask-the-map cards, and badge share."""

from __future__ import annotations

import os
from pathlib import Path
import re
import socket
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, with_synth_ot_registry  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def views(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("kan229_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=["open_core", "share_alike"])
    return out / "views"


def _write_v02_entry(
    papers_root: Path,
    paper_id: str,
    n_claims: int,
    *,
    contributor: str,
    agent: str = "claude-code",
    model: str = "claude-sonnet-4-5",
    rests_on: str = "text",
    year: int = 2025,
) -> Path:
    shard = paper_id[:7]
    dest = papers_root / shard / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.2", "paper_id": paper_id}
    paper_doc = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmcid": paper_id,
        "title": f"FAKE study on {paper_id}",
        "year": year,
        "journal": "FAKE Journal",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {
            "contributor": contributor,
            "agent": agent,
            "model": model,
        },
    }
    contexts = [
        {
            "context_id": "ctx1",
            "taxon": HUMAN,
            "anatomy": [{"kind": "anatomy", "label": "FAKE_TISSUE"}],
            "cell_type": [],
            "model_system": "human_in_vivo",
            "sex": "not_reported",
            "age_or_stage": "not_reported",
        }
    ]
    experiments = [
        {
            "experiment_id": "exp1",
            "locator": "Figure 1",
            "assay": "UNRESOLVED:FAKE_ASSAY",
            "design": "cross_sectional",
            "context_id": "ctx1",
            "reported_n": "not_reported",
            "reported_unit": "not_reported",
            "data_availability": {"kind": "not_deposited", "accession_or_file": None},
        }
    ]
    claims = [
        {
            "claim_id": f"c{i + 1:03d}",
            "subject": {"kind": "rna", "label": f"FAKE_GENE_{i + 1}"},
            "predicate": "differs_between",
            "object": {"kind": "disease", "label": "FAKE_DISEASE_A"},
            "direction": "increase",
            "comparison": {"type": "two_group", "comparator": {"label": "FAKE_HEALTHY_GROUP"}},
            "context_id": "ctx1",
            "significance": "not_reported",
            "claim_type": "qualitative_result",
            "asserted_strength": "associational",
            "author_certainty": "demonstrated",
            "backed_by": ["exp1"],
            "rests_on": rests_on if i == 0 else "text",
            "locator": {"section": "Figure 1" if rests_on in ("figure", "both") and i == 0 else "Results"},
        }
        for i in range(n_claims)
    ]
    (dest / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (dest / "experiments.yaml").write_text(
        yaml.safe_dump({**head, "models": [], "contexts": contexts, "experiments": experiments}, sort_keys=False),
        encoding="utf-8",
    )
    (dest / "claims.yaml").write_text(
        yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False),
        encoding="utf-8",
    )
    return dest


def _git_commit_at(repo_dir: Path, message: str, iso_date: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test Runner",
        "GIT_AUTHOR_EMAIL": "test-runner",
        "GIT_COMMITTER_NAME": "Test Runner",
        "GIT_COMMITTER_EMAIL": "test-runner",
        "GIT_AUTHOR_DATE": iso_date,
        "GIT_COMMITTER_DATE": iso_date,
    }
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True, env=env)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-q", "-m", message], check=True, env=env)


@pytest.fixture(scope="module")
def built_kan229_site(
    tmp_path_factory: pytest.TempPathFactory, views: Path, reg: Registry
) -> tuple[Path, Path, Path]:
    base = tmp_path_factory.mktemp("kan229_git_repo")
    subprocess.run(["git", "init", "-q", str(base)], check=True)
    papers_root = base / "papers"

    # Commit 1 (2026-12-01): Alice adds a Text + Figures (both) paper with Claude
    e1 = _write_v02_entry(
        papers_root,
        "PMC0000301",
        5,
        contributor="FakeAlice",
        agent="claude-code",
        model="claude-opus-4-6",
        rests_on="both",
        year=2024,
    )
    assert validate_entry(e1, reg=reg) == []
    _git_commit_at(base, "Add PMC0000301", "2026-12-01T10:00:00Z")

    # Commit 2 (2026-12-02): Alice adds a Text-only paper with Gemini, Bob adds a figure-only paper with GPT
    e2 = _write_v02_entry(
        papers_root,
        "PMC0000302",
        3,
        contributor="FakeAlice",
        agent="antigravity",
        model="gemini-3.1-pro",
        rests_on="text",
        year=2025,
    )
    e3 = _write_v02_entry(
        papers_root,
        "PMC0000303",
        4,
        contributor="FakeBob",
        agent="codex",
        model="GPT-6 Astra Pro",
        rests_on="figure",
        year=2025,
    )
    assert validate_entry(e2, reg=reg) == []
    assert validate_entry(e3, reg=reg) == []
    _git_commit_at(base, "Add PMC0000302 and PMC0000303", "2026-12-02T14:00:00Z")

    # Commit 3 (2026-12-04): Bob adds an entry with adversarial XSS payload in provenance.model/agent -> grouped as Other
    e4 = _write_v02_entry(
        papers_root,
        "PMC0000304",
        2,
        contributor="FakeBob",
        agent='<script>alert("agent")</script>',
        model='<img src=x onerror=alert("xss")>',
        rests_on="text",
        year=2026,
    )
    assert validate_entry(e4, reg=reg) == []
    _git_commit_at(base, "Add PMC0000304", "2026-12-04T09:00:00Z")

    exp_dir = base / "export"
    site_dir = base / "dist"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-05 19:00 UTC",
        site_url="https://agents4bio.com",
        github_repo="Harlan144/Agents4Bio",
        papers_root=papers_root,
    )
    return exp_dir, site_dir, papers_root


def test_depth_badges_no_data_badge_and_figure_reader_award(
    built_kan229_site: tuple[Path, Path, Path],
) -> None:
    _, site_dir, _ = built_kan229_site

    papers_html = (site_dir / "papers" / "index.html").read_text(encoding="utf-8")
    live_html = (site_dir / "live" / "index.html").read_text(encoding="utf-8")
    alice_html = (site_dir / "contributors" / "fakealice" / "index.html").read_text(encoding="utf-8")
    bob_html = (site_dir / "contributors" / "fakebob" / "index.html").read_text(encoding="utf-8")

    # Only Text and Text + Figures exist — NO + Data badges or Data Reproducer awards yet
    for doc in (papers_html, live_html, alice_html, bob_html):
        assert "+ Data" not in doc
        assert "Data Reproducer" not in doc

    assert "2 Text + Figures &middot; 2 Text" in papers_html
    assert "2 Text + Figures &middot; 2 Text" in live_html
    assert '<span class="depth-badge is-figures">Text + Figures</span>' in papers_html
    assert '<span class="depth-badge is-text">Text</span>' in papers_html

    # Alice has 1 Text + Figures (PMC0000301) and 1 Text (PMC0000302) -> Close Reader now unlocks at 5+
    assert "1 Text + Figures &middot; 1 Text" in alice_html
    assert '<span class="depth-badge is-figures">Text + Figures</span>' in alice_html
    assert '<span class="depth-badge is-text">Text</span>' in alice_html
    fig_locked_m = re.search(r'<article class="award-card is-locked">(?:(?!</article>).)*?Close Reader(?:(?!</article>).)*?</article>', alice_html, re.S)
    assert fig_locked_m is not None
    assert "4 more Text + Figures papers" in fig_locked_m.group(0)
    assert any(a["key"] == "figure_reader" and a["earned"] for a in web_build._contributor_awards(5, 100, n_figure_papers=5))


def test_models_and_agents_grouping_xss_hygiene_and_caveat(
    built_kan229_site: tuple[Path, Path, Path],
) -> None:
    _, site_dir, _ = built_kan229_site

    # Unit checks for strict canonical model & agent bucketing
    assert web_build._classify_model_family("claude-opus-4-6") == "Claude"
    assert web_build._classify_model_family("Opus 5") == "Claude"
    assert web_build._classify_model_family("claude-haiku-4-5") == "Claude"
    assert web_build._classify_model_family("gemini-3.1-pro") == "Gemini"
    assert web_build._classify_model_family("GPT-6 Astra Pro") == "GPT"
    assert web_build._classify_model_family("o3-mini") == "GPT"
    assert web_build._classify_model_family("fake-model-1") == "Other"
    assert web_build._classify_model_family("deepseek-r1") == "Other"
    assert web_build._classify_model_family("llama-3.3-70b") == "Other"
    assert web_build._classify_model_family('<script>alert(1)</script>') == "Other"

    for raw_undisclosed in (
        None,
        "",
        "   ",
        "undisclosed",
        "Undisclosed",
        "not disclosed",
        "not exposed",
        "not exposed by client",
        "unknown",
        "default",
        "N/A",
        "none",
        "unspecified",
        "antigravity",
    ):
        assert web_build._classify_model_family(raw_undisclosed) == "Undisclosed", raw_undisclosed

    # Exact models, maker grouping, suffix stripping, two-model strings, and unlisted handling
    assert web_build._classify_model("Opus 5") == {"maker": "Claude", "label": "Opus 5", "unlisted_raw": None}
    assert web_build._classify_model("claude-opus-5") == {"maker": "Claude", "label": "Opus 5", "unlisted_raw": None}
    assert web_build._classify_model("Opus 5.5") == {"maker": "Claude", "label": "Opus 5.5", "unlisted_raw": None}
    assert web_build._classify_model("claude-opus-5-5") == {"maker": "Claude", "label": "Opus 5.5", "unlisted_raw": None}
    assert web_build._classify_model("claude-opus-5-5[1m]") == {"maker": "Claude", "label": "Opus 5.5", "unlisted_raw": None}
    assert web_build._classify_model("Fable 5.2") == {"maker": "Claude", "label": "Fable 5.2", "unlisted_raw": None}
    assert web_build._classify_model("claude-fable-5-2") == {"maker": "Claude", "label": "Fable 5.2", "unlisted_raw": None}
    assert web_build._classify_model("Sonnet 5.5") == {"maker": "Claude", "label": "Sonnet 5.5", "unlisted_raw": None}
    assert web_build._classify_model("Haiku 5.5") == {"maker": "Claude", "label": "Haiku 5.5", "unlisted_raw": None}
    assert web_build._classify_model("qwen3.6:27b-q8_0") == {"maker": "Qwen", "label": "Qwen 3.6 27B", "unlisted_raw": None}
    assert web_build._classify_model("Qwen 3.6 27B") == {"maker": "Qwen", "label": "Qwen 3.6 27B", "unlisted_raw": None}
    assert web_build._classify_model("claude-opus-5 + qwen3.6:27b-q8_0") == {"maker": "Claude", "label": "Opus 5", "unlisted_raw": None}
    assert web_build._classify_model("Opus 5.5 (triage: qwen3.6:27b)") == {"maker": "Claude", "label": "Opus 5.5", "unlisted_raw": None}
    assert web_build._classify_model("claude") == {"maker": "Claude", "label": "version not given", "unlisted_raw": "claude"}
    assert web_build._classify_model("gemini") == {"maker": "Gemini", "label": "version not given", "unlisted_raw": "gemini"}
    assert web_build._classify_model("gpt-7") == {"maker": "GPT", "label": "unlisted version", "unlisted_raw": "gpt-7"}
    assert web_build._classify_model("deepseek-r1") == {"maker": "Other", "label": None, "unlisted_raw": "deepseek-r1"}

    assert web_build._classify_agent_tool("claude-code") == "Claude Code"
    assert web_build._classify_agent_tool("antigravity") == "Antigravity (agy)"
    assert web_build._classify_agent_tool("codex") == "Codex"
    assert web_build._classify_agent_tool("codex-cli") == "Codex"
    assert web_build._classify_agent_tool("Codex CLI") == "Codex"
    assert web_build._classify_agent_tool("ChatGPT") == "ChatGPT"
    assert web_build._classify_agent_tool("a4b") == "Other"
    assert web_build._classify_agent_tool('<script>alert(1)</script>') == "Other"

    for rel in ("live/index.html", "points/index.html", "contributors/fakealice/index.html", "contributors/fakebob/index.html"):
        html_txt = (site_dir / rel).read_text(encoding="utf-8")
        assert "Agents &amp; models (self-reported)" in html_txt
        assert "&amp;amp;" not in html_txt
        assert "Self-reported per paper provenance." in html_txt
        for expected in ("Claude", "Gemini", "GPT", "Qwen", "Undisclosed", "Other", "Codex", "ChatGPT"):
            assert expected in html_txt
        assert "provenance-bar-fill is-undisclosed" in html_txt
        assert "provenance-legend" in html_txt
        assert "Codex CLI" not in html_txt
        # Hostile provenance XSS strings and raw unlisted strings must NEVER render
        assert "<script>alert" not in html_txt
        assert "<img src=x onerror" not in html_txt
        assert "fake-model" not in html_txt


def test_exact_models_by_maker_unlisted_logging_and_raw_string_isolation(
    tmp_path: Path, views: Path, reg: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    papers_root = tmp_path / "papers"
    samples = [
        ("PMC0000401", "FakeAlice", "claude-code", "Opus 5"),
        ("PMC0000402", "FakeAlice", "claude-code", "claude-opus-5-5[1m]"),
        ("PMC0000403", "FakeAlice", "claude-code", "claude-fable-5-2"),
        ("PMC0000404", "FakeBob", "a4b", "qwen3.6:27b-q8_0"),
        ("PMC0000405", "FakeBob", "codex", "Opus 5 + qwen3.6:27b-q8_0"),
        ("PMC0000406", "FakeCarol", "ChatGPT", "gpt-7"),
        ("PMC0000407", "FakeCarol", "antigravity", "antigravity"),
        ("PMC0000408", "FakeCarol", "claude-code", "deepseek-r1-raw-sentinel"),
        ("PMC0000409", "FakeDave", "codex", "claude"),
    ]
    for pid, contrib, agent, model in samples:
        e_dir = _write_v02_entry(papers_root, pid, 2, contributor=contrib, agent=agent, model=model)
        assert validate_entry(e_dir, reg=reg) == []

    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "dist"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    capsys.readouterr()
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-09 16:30 UTC",
        site_url="https://agents4bio.com",
        papers_root=papers_root,
    )
    stdout = capsys.readouterr().out
    assert "unlisted provenance.model values" in stdout
    assert "'deepseek-r1-raw-sentinel': 1" in stdout
    assert "'gpt-7': 1" in stdout
    assert "'claude': 1" in stdout

    live_html = (site_dir / "live" / "index.html").read_text(encoding="utf-8")
    # Opus 5 (PMC0000401 + PMC0000405 two-model = 2) stays distinct from Opus 5.5 (1), Fable 5.2 (1), Qwen 3.6 27B (1)
    assert '<span class="provenance-sublabel">Opus 5</span><span class="provenance-subcount">2</span>' in live_html
    assert '<span class="provenance-sublabel">Opus 5.5</span><span class="provenance-subcount">1</span>' in live_html
    assert '<span class="provenance-sublabel">Fable 5.2</span><span class="provenance-subcount">1</span>' in live_html
    assert '<span class="provenance-sublabel">Qwen 3.6 27B</span><span class="provenance-subcount">1</span>' in live_html
    assert '<span class="provenance-sublabel">unlisted version</span><span class="provenance-subcount">1</span>' in live_html
    assert '<span class="provenance-sublabel">version not given</span><span class="provenance-subcount">1</span>' in live_html
    assert "ChatGPT" in live_html
    assert "Codex CLI" not in live_html

    # Raw contributor model strings must never appear in any HTML page or paper JSON shard
    for built_file in list(site_dir.rglob("*.html")) + list((site_dir / "papers" / "shards").rglob("*.json")):
        txt = built_file.read_text(encoding="utf-8")
        assert "deepseek-r1-raw-sentinel" not in txt, built_file
        assert "claude-opus-5-5[1m]" not in txt, built_file
        assert "qwen3.6:27b-q8_0" not in txt, built_file
        assert "gpt-7" not in txt, built_file


def test_staged_1m_milestone_ladder_progression(
    built_kan229_site: tuple[Path, Path, Path],
) -> None:
    _, site_dir, _ = built_kan229_site

    cases = [
        (17, 100, 1, "17 / 100 papers (17%) toward Milestone 1"),
        (150, 1_000, 2, "150 / 1,000 papers (15%) toward Milestone 2"),
        (2_500, 10_000, 3, "2,500 / 10,000 papers (25%) toward Milestone 3"),
        (150_000, 1_000_000, 5, "150,000 / 1,000,000 papers (15%) toward Milestone 5"),
        (1_000_000, 1_000_000, 5, "1,000,000 / 1,000,000 papers (100%) toward 1M goal"),
    ]
    for count, expected_target, expected_num, expected_snippet in cases:
        ms = web_build._staged_milestone_state(count)
        assert ms["target"] == expected_target
        assert ms["milestone_num"] == expected_num
        assert expected_snippet in ms["headline"]
        assert [r["label"] for r in ms["rungs"]] == ["100", "1k", "10k", "100k", "1M"]

    for rel in ("index.html", "live/index.html", "points/index.html"):
        html_txt = (site_dir / rel).read_text(encoding="utf-8")
        assert "Roadmap to 1,000,000 papers" in html_txt
        assert "4 / 100 papers (4%) toward Milestone 1" in html_txt
        for label in ("100", "1k", "10k", "100k", "1M"):
            assert f">{label}</span>" in html_txt


def test_cumulative_svg_timeline_git_and_non_git_fallback(
    tmp_path: Path, built_kan229_site: tuple[Path, Path, Path]
) -> None:
    exp_dir, site_dir, papers_root = built_kan229_site

    live_html = (site_dir / "live" / "index.html").read_text(encoding="utf-8")
    assert 'class="timeline-chart-svg"' in live_html
    assert 'data-history-mode="git"' in live_html
    assert "2026-12-01" in live_html
    assert "2026-12-02" in live_html
    assert "2026-12-04" in live_html
    assert "4 papers &middot; 14 claims" in live_html
    assert 'class="timeline-line-papers"' in live_html
    assert 'class="timeline-line-claims"' in live_html

    # Batched git history points are cumulative: 1 (5) -> 3 (12) -> 4 (14)
    export = web_build.load_checked_export(exp_dir, REPO_ROOT)
    tl_git = web_build._collect_cumulative_timeline(export, papers_root)
    assert tl_git["history_mode"] == "git"
    assert tl_git["points"] == [
        {"label": "2026-12-01", "cum_papers": 1, "cum_claims": 5},
        {"label": "2026-12-02", "cum_papers": 3, "cum_claims": 12},
        {"label": "2026-12-04", "cum_papers": 4, "cum_claims": 14},
    ]

    # Non-git fallback renders cleanly without crashing and shows subtle note
    non_git_papers = tmp_path / "non_git_papers"
    non_git_papers.mkdir()
    tl_fallback = web_build._collect_cumulative_timeline(export, non_git_papers)
    assert tl_fallback["history_mode"] == "year_fallback"
    assert "Git commit history unavailable" in tl_fallback["note"]
    assert tl_fallback["points"][-1]["cum_papers"] == 4
    assert tl_fallback["points"][-1]["cum_claims"] == 14

    # Synthetic export-only build (no papers_root) succeeds cleanly
    exp_only_dist = tmp_path / "dist_export_only"
    web_build.build_first_slice(exp_dir, exp_only_dist, repo_root=REPO_ROOT, papers_root=tmp_path / "missing_papers")
    exp_only_live = (exp_only_dist / "live" / "index.html").read_text(encoding="utf-8")
    assert "Provenance metadata not available in this export-only build." in exp_only_live
    assert 'class="timeline-chart-svg"' in exp_only_live


def test_what_you_can_ask_on_map_and_about_plus_badge_share_and_nits(
    built_kan229_site: tuple[Path, Path, Path],
) -> None:
    _, site_dir, _ = built_kan229_site

    for rel in ("map/index.html", "about/index.html"):
        html_txt = (site_dir / rel).read_text(encoding="utf-8")
        assert "What you can ask the map" in html_txt
        assert "Supplementary signals buried across papers" in html_txt
        assert "Contradictions &amp; honest null results" in html_txt
        assert "Effect sizes across conditions, models &amp; meta-analyses" in html_txt
        assert "Methods, benchmarks &amp; broader biological concepts" in html_txt
        assert "experimental methods, assay performance benchmarks, and broader biological concepts" in html_txt

    # 1-click copyable Markdown badge on /contributors/<slug>/
    alice_html = (site_dir / "contributors" / "fakealice" / "index.html").read_text(encoding="utf-8")
    assert "Share your badge" in alice_html
    assert "data-badge-share" in alice_html
    assert "data-badge-input" in alice_html
    assert "data-copy-badge" in alice_html
    assert "[Agents for Biology contributor: FakeAlice (Rank #1 · 2 papers)](https://agents4bio.com/contributors/fakealice/)" in alice_html

    ms_20 = web_build._contributor_next_milestone(20)
    assert ms_20["target"] == 25
    assert ms_20["label"] == "Cartographer"
    assert "Pathway Pioneer" not in ms_20["caption"]
    ms_55 = web_build._contributor_next_milestone(55)
    assert ms_55["label"] == "Atlas Architect"
    assert "All paper milestones unlocked" in ms_55["caption"]

    # Sonnet Nit 2: app.js restores focus to <summary> on Escape & keeps zero innerHTML
    app_js = (site_dir / "assets" / "app.js").read_text(encoding="utf-8")
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
        assert forbidden not in app_js
    assert "summary.focus()" in app_js
    assert "data-copy-badge" in app_js

    # Sonnet Nit 3: site.css guards .nav-live-dot in prefers-reduced-motion & keeps zero hex colors
    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    css_no_comments = re.sub(r"/\*.*?\*/", "", site_css, flags=re.S)
    assert not re.findall(r"#[0-9A-Fa-f]{3,8}\b", css_no_comments)
    reduced_sec = site_css.split("@media (prefers-reduced-motion: reduce)", 1)[1].split("}", 15)[-1]
    assert ".nav-live-dot" in site_css.split("@media (prefers-reduced-motion: reduce)", 1)[1].split("/* Responsive", 1)[0]

    # Deliverable 1: .github/workflows/pages.yml adds fetch-depth: 0 ONLY on build job checkout
    pages_yml = (REPO_ROOT / ".github" / "workflows" / "pages.yml").read_text(encoding="utf-8")
    build_job = pages_yml.split("  build:", 1)[1].split("  deploy:", 1)[0]
    publish_job = pages_yml.split("  publish-map-release:", 1)[1]
    assert "fetch-depth: 0" in build_job
    assert "fetch-depth: 0" not in publish_job
    assert "verify_ot_slice.py" in build_job
    assert "ot-materialize-views" in build_job


def test_partial_git_match_unreadable_yaml_markdown_escape_and_escape_focus(
    tmp_path: Path, built_kan229_site: tuple[Path, Path, Path]
) -> None:
    exp_dir, site_dir, papers_root = built_kan229_site
    export = web_build.load_checked_export(exp_dir, REPO_ROOT)

    # 1. Partial git match: 4 committed papers + 1 untracked paper must keep git dates & report exact counts
    partial_export = {
        **export,
        "papers": [
            *export["papers"],
            {
                "paper_id": "PMC0000399",
                "title": "FAKE untracked preview study",
                "year": 2026,
                "journal": "FAKE Journal",
                "contributor": "FakeAlice",
                "entry_rel": "papers/PMC0000/PMC0000399",
                "url": None,
                "licence": "CC-BY-4.0",
                "retracted": False,
                "claims_in_paper": 6,
                "claims_on_exported_pages": 0,
                "diseases": [],
            },
        ],
    }
    tl_partial = web_build._collect_cumulative_timeline(partial_export, papers_root)
    assert tl_partial["history_mode"] == "git"
    assert tl_partial["matched_count"] == 4
    assert tl_partial["unmatched_count"] == 1
    assert "4 of 5 papers" in tl_partial["note"]
    assert "1 untracked paper placed at 2026-12-04" in tl_partial["note"]
    assert tl_partial["points"] == [
        {"label": "2026-12-01", "cum_papers": 1, "cum_claims": 5},
        {"label": "2026-12-02", "cum_papers": 3, "cum_claims": 12},
        {"label": "2026-12-04", "cum_papers": 5, "cum_claims": 20},
    ]

    # 2. Legacy paper.yaml omitting `provenance` or claims.yaml omitting `claims` must NOT trigger unreadable notice;
    #    corrupted claims.yaml OR corrupted paper.yaml MUST be counted and surfaced loudly.
    legacy_root = tmp_path / "legacy_papers"
    legacy_entry = legacy_root / "PMC0000" / "PMC0000301"
    legacy_entry.mkdir(parents=True, exist_ok=True)
    (legacy_entry / "claims.yaml").write_text("schema_version: '0.1'\npaper_id: PMC0000301\n", encoding="utf-8")
    (legacy_entry / "paper.yaml").write_text("schema_version: '0.1'\npaper_id: PMC0000301\ntitle: Legacy study\n", encoding="utf-8")

    meta_legacy = web_build._load_papers_metadata(export, legacy_root, REPO_ROOT)
    assert meta_legacy["unreadable_entries"] == []
    legacy_dist = tmp_path / "legacy_dist"
    web_build.build_first_slice(exp_dir, legacy_dist, repo_root=REPO_ROOT, papers_root=legacy_root)
    for rel in ("papers/index.html", "live/index.html", "points/index.html", "contributors/fakealice/index.html"):
        txt = (legacy_dist / rel).read_text(encoding="utf-8")
        assert "data-unreadable-metadata-notice" not in txt
        assert "&amp;amp;" not in txt

    corrupt_root = tmp_path / "corrupt_papers"
    corrupt_entry = corrupt_root / "PMC0000" / "PMC0000301"
    corrupt_entry.mkdir(parents=True, exist_ok=True)
    (corrupt_entry / "claims.yaml").write_text("claims: [unclosed_bracket\n", encoding="utf-8")
    (corrupt_entry / "paper.yaml").write_text("- not-a-mapping\n", encoding="utf-8")

    meta_corrupt = web_build._load_papers_metadata(export, corrupt_root, REPO_ROOT)
    assert meta_corrupt["unreadable_entries"] == [
        {"paper_id": "PMC0000301", "file": "claims.yaml", "reason": "unreadable_yaml"},
        {"paper_id": "PMC0000301", "file": "paper.yaml", "reason": "invalid_structure"},
    ]
    corrupt_dist = tmp_path / "corrupt_dist"
    web_build.build_first_slice(exp_dir, corrupt_dist, repo_root=REPO_ROOT, papers_root=corrupt_root)
    for rel in ("papers/index.html", "live/index.html", "points/index.html", "contributors/fakealice/index.html"):
        txt = (corrupt_dist / rel).read_text(encoding="utf-8")
        assert "data-unreadable-metadata-notice" in txt
        assert "PMC0000301 (claims.yaml)" in txt
        assert "PMC0000301 (paper.yaml)" in txt

    # 3. Escape Markdown brackets in badge_md and escape `title` via e(title) in _render_provenance_card
    hero_html = web_build._render_contributor_hero(
        "Fake[Alice]",
        2,
        8,
        28,
        "https://agents4bio.com/contributors/fake_alice/",
        rank=1,
        total_contributors=2,
    )
    assert r"[Agents for Biology contributor: Fake\[Alice\] (Rank #1 · 2 papers)](https://agents4bio.com/contributors/fake_alice/)" in hero_html
    prov_card = web_build._render_provenance_card(None, title='<script>alert("t")</script>')
    assert "<script>alert" not in prov_card
    assert "&lt;script&gt;alert(&quot;t&quot;)&lt;/script&gt;" in prov_card

    # 4. Tightened Escape activeDrop lookup in app.js
    app_js = (site_dir / "assets" / "app.js").read_text(encoding="utf-8")
    assert "var focusedDrop = null;" in app_js
    assert "var firstOpenDrop = null;" in app_js
    assert "summaryEl === activeEl" in app_js
    assert "var activeDrop = focusedDrop || firstOpenDrop;" in app_js
