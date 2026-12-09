"""KAN-251: Agent and Model Showdown board on /points/#models."""

from __future__ import annotations

from pathlib import Path
import socket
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
import web.gamification as web_gami  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, with_synth_ot_registry  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


def _write_prov_entry(
    papers_root: Path,
    paper_id: str,
    contributor: str,
    *,
    agent: str,
    model: str,
    n_claims: int,
    n_figure_claims: int,
    rests_on_choice: str = "figure",
) -> Path:
    dest = papers_root / paper_id[:7] / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.2", "paper_id": paper_id}
    paper_doc = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmcid": paper_id,
        "doi": None,
        "title": f"FAKE showdown study {paper_id}",
        "year": 2026,
        "journal": "FAKE Journal",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {"contributor": contributor, "agent": agent, "model": model},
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
            "disease_state": {"kind": "disease", "id": DISEASE, "label": "synthetic fixture condition A"},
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
            "claim_id": f"c{i + 1:02d}",
            "subject": {"kind": "rna", "label": f"FAKE_RNA_{i + 1}"},
            "predicate": "differs_between",
            "object": {"kind": "disease", "id": DISEASE, "label": "synthetic fixture condition A"},
            "direction": "increase",
            "comparison": {"type": "two_group", "comparator": {"label": "FAKE_CONTROL"}},
            "context_id": "ctx1",
            "significance": "not_reported",
            "claim_type": "qualitative_result",
            "asserted_strength": "associational",
            "author_certainty": "demonstrated",
            "backed_by": ["exp1"],
            "rests_on": rests_on_choice if i < n_figure_claims else "text",
            "locator": {"section": "Figure 1" if i < n_figure_claims else "Results"},
        }
        for i in range(n_claims)
    ]
    (dest / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (dest / "experiments.yaml").write_text(
        yaml.safe_dump({**head, "models": [], "contexts": contexts, "experiments": experiments}, sort_keys=False),
        encoding="utf-8",
    )
    (dest / "claims.yaml").write_text(yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False), encoding="utf-8")
    return dest


def test_agent_model_showdown_aggregation_zero_guards_and_escaping() -> None:
    meta = {
        "by_paper": {
            "P1": {
                "has_provenance": True,
                "agent_tool": "Claude Code",
                "model_family": "Claude",
                "contributor": "alice",
                "total_claims": 1,
                "figure_claims": 1,
                "has_data": True,
                "has_data_reproduced": True,
                "in_export_papers": True,
            },
            "P2": {
                "has_provenance": True,
                "agent_tool": "Claude Code",
                "model_family": "Claude",
                "contributor": "bob",
                "total_claims": 3,
                "figure_claims": 1,
                "has_data": False,
                "has_data_reproduced": False,
                "in_export_papers": True,
            },
            "P3": {
                "has_provenance": True,
                "agent_tool": "Claude Code",
                "model_family": "Claude",
                "contributor": "carol",
                "total_claims": 5,
                "figure_claims": 0,
                "has_data": False,
                "has_data_reproduced": False,
                "in_export_papers": True,
            },
            "P4": {
                "has_provenance": True,
                "agent_tool": "Antigravity (agy)",
                "model_family": "Gemini",
                "contributor": "alice",
                "total_claims": 0,
                "figure_claims": 0,
                "has_data": False,
                "has_data_reproduced": False,
                "in_export_papers": True,
            },
            "P5_HOSTILE": {
                "has_provenance": True,
                "agent_tool": "Codex<script>alert(1)</script>",
                "model_family": "GPT",
                "contributor": "alice",
                "total_claims": 2,
                "figure_claims": 1,
                "has_data": False,
                "has_data_reproduced": False,
                "in_export_papers": True,
            },
            "P6_NOT_IN_EXPORT": {
                "has_provenance": True,
                "agent_tool": "Claude Code",
                "model_family": "Claude",
                "contributor": "dave",
                "total_claims": 99,
                "figure_claims": 99,
                "has_data": False,
                "has_data_reproduced": False,
                "in_export_papers": False,
            },
        }
    }
    show = web_gami.compute_agent_model_showdown(
        meta,
        agreement_min_checks=20,
        review_stats={
            "models": {
                "Claude": {"checked": 25, "conflicts": 2},
                "Gemini": {"checked": 19, "conflicts": 5},
            }
        },
    )
    assert show["provenance_papers"] == 5
    by_model = {r["label"]: r for r in show["models"]}
    assert by_model["Claude"]["papers"] == 3
    assert by_model["Claude"]["contributors"] == 3
    assert by_model["Claude"]["rates_withheld"] is False
    assert by_model["Claude"]["claims"] == 9
    assert by_model["Claude"]["median_claims"] == 3.0
    assert by_model["Claude"]["figure_share_pct"] == 22.2
    assert by_model["Claude"]["data_papers"] == 1
    assert by_model["Claude"]["reproduced_papers"] == 1
    assert by_model["Claude"]["agreement_pct"] == 92.0

    # Rows with < 3 contributors withhold median and figure share; < 20 checks withholds agreement.
    assert by_model["GPT"]["contributors"] == 1
    assert by_model["GPT"]["rates_withheld"] is True
    assert by_model["GPT"]["median_claims"] is None
    assert by_model["GPT"]["figure_share_pct"] is None
    assert by_model["Gemini"]["claims"] == 0
    assert by_model["Gemini"]["figure_share_pct"] is None
    assert by_model["Gemini"]["agreement_pct"] is None

    rendered = web_gami.render_agent_model_showdown_section(show)
    assert "<th>Contributors</th>" in rendered
    assert "at least" in rendered or "3+ contributors" in rendered
    assert "<script>" not in rendered
    assert "Codex&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "contributor-declared" in rendered


def test_agent_model_showdown_renders_on_points_and_links_from_live(tmp_path: Path) -> None:
    papers_root = tmp_path / "papers"
    tables_dir = tmp_path / "tables"
    views_dir = tmp_path / "views"
    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "dist"

    entries = [
        _write_prov_entry(
            papers_root, "PMC0000971", "alice", agent="claude-code", model="claude-sonnet-4-5", n_claims=4, n_figure_claims=3
        ),
        _write_prov_entry(
            papers_root, "PMC0000972", "bob", agent="agy", model="gemini-2.5-pro", n_claims=2, n_figure_claims=1,
            rests_on_choice="both",
        ),
        _write_prov_entry(
            papers_root, "PMC0000974", "dave", agent="agy", model="gemini-2.5-pro", n_claims=2, n_figure_claims=1,
            rests_on_choice="figure",
        ),
        _write_prov_entry(
            papers_root, "PMC0000975", "eve", agent="agy", model="gemini-2.5-pro", n_claims=2, n_figure_claims=1,
            rests_on_choice="both",
        ),
        _write_prov_entry(
            papers_root, "PMC0000973", "carol", agent="codex", model="gpt-5", n_claims=2, n_figure_claims=0
        ),
        _write_prov_entry(
            papers_root, "PMC0000976", "frank", agent="codex-cli", model="not exposed by client", n_claims=1, n_figure_claims=0
        ),
    ]
    build_open_targets_tables(OT_FIXTURE, tables_dir)
    compile_edge_views(tables_dir, views_dir, combine=["open_core", "share_alike"])
    reg = with_synth_ot_registry(Registry.load(REPO_ROOT))
    for e_dir in entries:
        assert validate_entry(e_dir, reg=reg) == []

    export_site_data([DISEASE], papers_root, views_dir, exp_dir, include_share_alike=False, reg=reg)
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-07 15:45 UTC",
        site_url="https://agents4bio.com",
        papers_root=papers_root,
    )

    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    assert 'id="models"' in points_html
    models_sec = points_html.split('id="models"', 1)[1].split("</section>", 1)[0]
    for expected in ("Claude Code", "Antigravity (agy)", "Codex", "Claude", "Gemini", "GPT"):
        assert expected in models_sec
    # Undisclosed is shown in the provenance breakdown card, not ranked in the showdown table
    assert "<td><strong>Undisclosed</strong></td>" not in models_sec
    assert "Codex CLI" not in models_sec
    # Gemini had 3 contributors with 3 of 6 claims resting on figure/"both" -> 50% share; 1-contributor rows keep median/share withheld.
    assert "<th>Contributors</th>" in models_sec
    assert "<td>3</td>" in models_sec
    assert "<td>50%</td>" in models_sec
    assert "Across 6 papers with self-reported provenance" in models_sec
    assert "Undisclosed" in points_html

    live_html = (site_dir / "live" / "index.html").read_text(encoding="utf-8")
    assert '../points/index.html#models' in live_html
    assert "Compare agents &amp; models" in live_html


def test_agent_model_showdown_classifiers_thresholds_and_sorting() -> None:
    # Classifier boundaries: opus/sonnet/haiku -> Claude, o1/o3/o4/codex -> GPT, agy -> Antigravity, unknown -> Other.
    assert web_build._classify_model_family("claude-opus-4") == "Claude"
    assert web_build._classify_model_family("sonnet-3.7") == "Claude"
    assert web_build._classify_model_family("haiku-3.5") == "Claude"
    assert web_build._classify_model_family("o1-preview") == "GPT"
    assert web_build._classify_model_family("o3-mini") == "GPT"
    assert web_build._classify_model_family("o4-mini") == "GPT"
    assert web_build._classify_model_family("gpt-5-codex") == "GPT"
    assert web_build._classify_model_family("completely-unknown-llm") == "Other"
    assert web_build._classify_model_family("deepseek-r1") == "Other"
    assert web_build._classify_model_family("undisclosed") == "Undisclosed"
    assert web_build._classify_model_family("not exposed by client") == "Undisclosed"
    assert web_build._classify_model_family("") == "Undisclosed"
    assert web_build._classify_model_family(None) == "Undisclosed"
    assert web_build._classify_agent_tool("agy-cli") == "Antigravity (agy)"
    assert web_build._classify_agent_tool("codex") == "Codex"
    assert web_build._classify_agent_tool("openai-codex") == "Codex"
    assert web_build._classify_agent_tool("ChatGPT") == "ChatGPT"
    assert web_build._classify_agent_tool("a4b") == "Other"
    assert web_build._classify_agent_tool("unknown-runner") == "Other"

    # Skewed claims list tests median vs mean (median([1, 1, 100]) == 1.0, mean == 34.0)
    # Exact boundary agreement_min_checks == 20: 20 checks shown, 19 withheld, conflicts subtracted, sorted desc.
    meta = {
        "by_paper": {
            "A1": {"has_provenance": True, "agent_tool": "Claude Code", "model_family": "Claude", "contributor": "u1",
                   "total_claims": 1, "figure_claims": 0, "has_data": False, "has_data_reproduced": False, "in_export_papers": True},
            "A2": {"has_provenance": True, "agent_tool": "Claude Code", "model_family": "Claude", "contributor": "u2",
                   "total_claims": 1, "figure_claims": 1, "has_data": False, "has_data_reproduced": False, "in_export_papers": True},
            "A3": {"has_provenance": True, "agent_tool": "Claude Code", "model_family": "Claude", "contributor": "u3",
                   "total_claims": 100, "figure_claims": 50, "has_data": False, "has_data_reproduced": False, "in_export_papers": True},
            "B1": {"has_provenance": True, "agent_tool": "Codex", "model_family": "GPT", "contributor": "u1",
                   "total_claims": 5, "figure_claims": 1, "has_data": False, "has_data_reproduced": False, "in_export_papers": True},
            "C1": {"has_provenance": True, "agent_tool": "Codex", "model_family": "Undisclosed", "contributor": "u4",
                   "total_claims": 3, "figure_claims": 1, "has_data": False, "has_data_reproduced": False, "in_export_papers": True},
        }
    }
    show = web_gami.compute_agent_model_showdown(
        meta,
        agreement_min_checks=20,
        review_stats={
            "models": {
                "Claude": {"checked": 20, "conflicts": 4},
                "GPT": {"checked": 19, "conflicts": 2},
            }
        },
    )
    assert [r["label"] for r in show["models"]] == ["Claude", "GPT"]
    assert {r["label"]: r["papers"] for r in show["agents"]}["Codex"] == 2
    assert show["models"][0]["median_claims"] == 1.0
    assert show["models"][0]["agreement_pct"] == 80.0
    assert show["models"][1]["agreement_pct"] is None
    assert "not yet measured" in web_gami.render_agent_model_showdown_section(show).lower() or "contributor-declared" in web_gami.render_agent_model_showdown_section(show).lower()
