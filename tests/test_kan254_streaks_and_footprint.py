"""KAN-254 Part B & KAN-253 Part B: Weekly contribution streaks, map footprint SVG, and contributor OG metadata."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402
import web.gamification as web_gami  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, SYNTH_GENE_A  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"


pytestmark = pytest.mark.usefixtures("no_network")

def _epoch(year: int, month: int, day: int, hour: int = 12) -> int:
    return int(datetime(year, month, day, hour, 0, tzinfo=timezone.utc).timestamp())


def test_weekly_streaks_across_iso_year_boundary_and_grace_period() -> None:
    contributors_doc = {
        "contributors": [
            {
                "contributor": "steady_alice",
                "entries": [
                    {"entry_rel": "papers/PMC1/PMC101"},  # 2025-W52 (Tue Dec 23 2025)
                    {"entry_rel": "papers/PMC1/PMC102"},  # 2026-W01 (Tue Dec 30 2025)
                    {"entry_rel": "papers/PMC1/PMC103"},  # 2026-W02 (Tue Jan 06 2026)
                ],
            },
            {
                "contributor": "lapsed_bob",
                "entries": [
                    {"entry_rel": "papers/PMC2/PMC201"},  # 2025-W50 (Tue Dec 09 2025)
                    {"entry_rel": "papers/PMC2/PMC202"},  # 2025-W51 (Tue Dec 16 2025)
                ],
            },
        ]
    }
    stamps = {
        "papers/PMC1/PMC101": _epoch(2025, 12, 23),
        "papers/PMC1/PMC102": _epoch(2025, 12, 30),
        "papers/PMC1/PMC103": _epoch(2026, 1, 6),
        "papers/PMC2/PMC201": _epoch(2025, 12, 9),
        "papers/PMC2/PMC202": _epoch(2025, 12, 16),
    }

    # Same week as PMC103 (Jan 8 2026) -> alice has 3-week active streak; bob lapsed (>=2w ago) -> current 0, best 2.
    res_same = web_gami.compute_contributor_weekly_streaks(
        contributors_doc, stamps, reference_ts=_epoch(2026, 1, 8), git_available=True
    )
    assert res_same["steady_alice"]["current_streak"] == 3
    assert res_same["steady_alice"]["best_streak"] == 3
    assert res_same["steady_alice"]["this_week_done"] is True
    assert res_same["lapsed_bob"]["current_streak"] == 0
    assert res_same["lapsed_bob"]["best_streak"] == 2

    # Next week Monday morning (Jan 12 2026, ref_week - 1 grace): alice keeps current_streak=3 with extend prompt.
    res_grace = web_gami.compute_contributor_weekly_streaks(
        contributors_doc, stamps, reference_ts=_epoch(2026, 1, 12), git_available=True
    )
    assert res_grace["steady_alice"]["current_streak"] == 3
    assert res_grace["steady_alice"]["this_week_done"] is False

    # Missing git history degrades cleanly to empty dict and empty HTML (no fake 0 streak).
    assert web_gami.compute_contributor_weekly_streaks(contributors_doc, stamps, reference_ts=_epoch(2026, 1, 8), git_available=False) == {}
    assert web_gami.render_contributor_streak_bar(res_same["steady_alice"], git_available=False) == ""


def test_map_footprint_svg_bounded_escaped_hex_free_and_linear() -> None:
    nodes = [
        {
            "id": f"n{i}",
            "label": f'GENE_{i}<script>alert("{i}")</script>',
            "kind": "gene" if i % 3 == 0 else ("disease" if i % 3 == 1 else "drug_or_perturbation"),
            "key": f"K:{i}",
            "has_registry_id": True,
        }
        for i in range(100)
    ]
    links = [
        {
            "source": f"n{i}",
            "target": f"n{(i + 1) % 100}",
            "papers": [{"paper_id": "PMC1", "claims": [{"claim_id": f"c{i}"}]}],
        }
        for i in range(100)
    ]
    export = {
        "contributors": {"contributors": [{"contributor": "alice", "entries": [{"paper_id": "PMC1"}]}]},
        "claims_map": {"nodes": nodes, "links": links},
    }
    fp = web_gami.compute_contributor_footprint("alice", export, max_nodes=18)
    assert len(fp["nodes"]) == 18
    assert fp["total_touched"] == 100

    html_svg = web_gami.render_contributor_footprint_svg('alice<img src=x>', {
        "contributors": {"contributors": [{"contributor": 'alice<img src=x>', "entries": [{"paper_id": "PMC1"}]}]},
        "claims_map": {"nodes": nodes, "links": links},
    })
    assert len(html_svg.encode("utf-8")) < 20000
    assert "<script>" not in html_svg
    assert "<img " not in html_svg
    assert re.search(r"#[0-9a-fA-F]{3,6}\b", html_svg) is None

    # Linear check: 3,000 links on 500 vs 8,000 nodes
    def _time_fp(n_nodes: int) -> float:
        ns = [{"id": f"n{i}", "label": f"N{i}", "kind": "gene", "key": f"K:{i}", "has_registry_id": True} for i in range(n_nodes)]
        ls = [{"source": f"n{i % 20}", "target": f"n{(i + 1) % 20}", "papers": [{"paper_id": "PMC1", "claims": [{"claim_id": "c1"}]}]} for i in range(3000)]
        ex = {"contributors": {"contributors": [{"contributor": "alice", "entries": [{"paper_id": "PMC1"}]}]}, "claims_map": {"nodes": ns, "links": ls}}
        t0 = time.perf_counter()
        out = web_gami.compute_contributor_footprint("alice", ex, max_nodes=18)
        dt = time.perf_counter() - t0
        assert len(out["nodes"]) == 18
        return dt

    t1 = _time_fp(500)
    t2 = _time_fp(8000)
    assert t2 < max(t1 * 8.0, 0.3)


def test_contributor_profile_renders_streak_footprint_and_og_meta(
    tmp_path: Path, views_dir: Path, synth_reg: Registry,
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "dist"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)

    def _add_paper(pid: str, when: str, contributor: str = "streak_alice") -> None:
        dest = papers / pid[:7] / pid
        dest.mkdir(parents=True, exist_ok=True)
        head = {"schema_version": "0.2", "paper_id": pid}
        (dest / "paper.yaml").write_text(
            yaml.safe_dump({
                **head,
                "registry_version": "2026.12.ensembl-verified-v0.2",
                "kind": "research",
                "pmcid": pid,
                "doi": None,
                "title": f"FAKE streak study {pid}",
                "year": 2026,
                "journal": "FAKE Journal",
                "access_status": "open_access_reuse",
                "license": "CC-BY-4.0",
                "retracted": False,
                "provenance": {"contributor": contributor, "agent": "claude-code", "model": "claude-sonnet-4-5"},
            }, sort_keys=False),
            encoding="utf-8",
        )
        (dest / "experiments.yaml").write_text(
            yaml.safe_dump({
                **head,
                "models": [],
                "contexts": [{
                    "context_id": "ctx1",
                    "taxon": HUMAN,
                    "anatomy": [{"kind": "anatomy", "label": "FAKE_TISSUE"}],
                    "cell_type": [],
                    "model_system": "human_in_vivo",
                    "sex": "not_reported",
                    "age_or_stage": "not_reported",
                    "disease_state": {"kind": "disease", "id": DISEASE, "label": "synthetic fixture condition A"},
                }],
                "experiments": [{
                    "experiment_id": "exp1",
                    "locator": "Figure 1",
                    "assay": "UNRESOLVED:FAKE_ASSAY",
                    "design": "cross_sectional",
                    "context_id": "ctx1",
                    "reported_n": "not_reported",
                    "reported_unit": "not_reported",
                    "data_availability": {"kind": "not_deposited", "accession_or_file": None},
                }],
            }, sort_keys=False),
            encoding="utf-8",
        )
        (dest / "claims.yaml").write_text(
            yaml.safe_dump({
                **head,
                "claims": [{
                    "claim_id": "c01",
                    "subject": {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"},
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
                    "rests_on": "text",
                    "locator": {"section": "Results"},
                }],
                "citations": [],
            }, sort_keys=False),
            encoding="utf-8",
        )
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test-runner",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test-runner",
            "GIT_AUTHOR_DATE": when,
            "GIT_COMMITTER_DATE": when,
        }
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", f"Add {pid}"], check=True, env=env)

    _add_paper("PMC0000980", "2026-11-23T12:00:00Z")
    _add_paper("PMC0000981", "2026-11-30T12:00:00Z")
    _add_paper("PMC0000982", "2026-12-07T12:00:00Z")
    _add_paper("PMC0000983", "2026-12-07T12:00:00Z", contributor="one_week_bob")

    for pid in ("PMC0000980", "PMC0000981", "PMC0000982", "PMC0000983"):
        assert validate_entry(papers / pid[:7] / pid, reg=synth_reg) == []

    export_site_data([DISEASE], papers, views_dir, exp_dir, include_share_alike=False, reg=synth_reg)
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-07 15:45 UTC",
        site_url="https://agents4bio.com",
        papers_root=papers,
    )

    prof_html = (site_dir / "contributors" / "streak_alice" / "index.html").read_text(encoding="utf-8")
    assert 'id="weekly-streak"' in prof_html
    assert "Active 3 weeks in a row" in prof_html
    assert "contribute this week" not in prof_html
    assert "Start this week" not in prof_html
    assert prof_html.index("Earned awards") < prof_html.index('id="weekly-streak"')
    assert 'id="map-footprint"' in prof_html
    assert 'class="footprint-svg"' in prof_html
    assert 'property="og:title" content="streak_alice - 3 papers, 3 claims (3-week streak) | Agents for Biology"' in prof_html
    assert f'<meta name="description" content="{web_build.META_DESCRIPTION}" />' in prof_html
    assert 'More on SYNTH_GENE_A' in prof_html
    assert 'a4b find-papers SYNTH_GENE_A' in prof_html

    bob_html = (site_dir / "contributors" / "one_week_bob" / "index.html").read_text(encoding="utf-8")
    assert 'id="weekly-streak"' not in bob_html
    assert "Active " not in bob_html
    assert 'property="og:title" content="one_week_bob - 1 paper, 1 claim | Agents for Biology"' in bob_html
    assert "week streak)" not in bob_html


def test_weekly_streaks_edge_boundaries_escaping_and_og_threshold() -> None:
    # k01/k02: Sunday 23:59 UTC (2026-12-06) belongs to week N, Monday 00:01 UTC (2026-12-07) belongs to week N+1.
    # Also test k05 (future entry ignored), k06/k07/k08 (gaps reset current streak, single week best>=1, grace week this_week_done=False).
    sun_late = int(datetime(2026, 12, 6, 23, 59, tzinfo=timezone.utc).timestamp())
    mon_early = int(datetime(2026, 12, 7, 0, 1, tzinfo=timezone.utc).timestamp())
    three_wks_ago = int(datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc).timestamp())
    future_ts = int(datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc).timestamp())

    contributors_doc = {
        "contributors": [
            {
                "contributor": "gapped_u",
                "entries": [
                    {"entry_rel": "papers/PMC1/PMC1"},
                    {"entry_rel": "papers/PMC1/PMC2"},
                    {"entry_rel": "papers/PMC1/PMC3"},
                ],
            },
            {
                "contributor": "single_wk_u",
                "entries": [{"entry_rel": "papers/PMC2/PMC4"}],
            },
            {
                "contributor": "two_wk_grace",
                "entries": [
                    {"entry_rel": "papers/PMC3/PMC5"},
                    {"entry_rel": "papers/PMC3/PMC6"},
                ],
            },
        ]
    }
    stamps = {
        "papers/PMC1/PMC1": three_wks_ago,
        "papers/PMC1/PMC2": sun_late,
        "papers/PMC1/PMC3": future_ts,
        "papers/PMC2/PMC4": sun_late,
        "papers/PMC3/PMC5": int(datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc).timestamp()),
        "papers/PMC3/PMC6": sun_late,
    }
    res = web_gami.compute_contributor_weekly_streaks(
        contributors_doc, stamps, reference_ts=mon_early, git_available=True
    )
    # gapped_u had 2026-11-16 (gap) + 2026-12-06 (ref_week - 1, grace week), future ignored
    assert res["gapped_u"]["active_weeks"] == 2
    assert res["gapped_u"]["current_streak"] == 1
    assert res["gapped_u"]["best_streak"] == 1
    assert res["gapped_u"]["this_week_done"] is False

    # Not 2-week grace: two weeks + one day later (2026-12-21) must lapse single_wk_u to 0
    two_wks_later = int(datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc).timestamp())
    lapsed = web_gami.compute_contributor_weekly_streaks(
        contributors_doc, stamps, reference_ts=two_wks_later, git_available=True
    )
    assert lapsed["single_wk_u"]["current_streak"] == 0
    assert lapsed["single_wk_u"]["best_streak"] == 1

    # Streaks < 2 weeks remain hidden; >= 2 weeks render neutral text with escaping
    assert web_gami.render_contributor_streak_bar(res["gapped_u"], git_available=True) == ""
    bar_html = web_gami.render_contributor_streak_bar(
        {"contributor": "steady", "current_streak": 2, "best_streak": 2, "active_weeks": 2, "this_week_done": False},
        git_available=True,
        top_topic_label='<script>T</script>',
        top_topic_cmd="a4b find-papers 'x<y>\"z'",
    )
    assert "Active 2 weeks in a row" in bar_html
    assert "<script>" not in bar_html
    assert "&lt;script&gt;T&lt;/script&gt;" in bar_html
    assert 'data-copy-text="a4b find-papers &#x27;x&lt;y&gt;&quot;z&#x27;"' in bar_html


def test_footprint_filtering_truncation_and_multi_contributor_linear_scaling() -> None:
    # Verify f06 (has_registry_id gate), f07 (kind gate), f08 (other contributor excluded),
    # f09 (highest paper count ranked first), f10 (14+ char label truncated with ...),
    # and k10-f05 multi-contributor one-pass parity & linear O(links) scaling across 10 vs 200 contributors.
    nodes = [
        {"id": "g_low", "label": "LOW_GENE", "kind": "gene", "has_registry_id": True},
        {"id": "g_high", "label": "LONG_GENE_NAME_123456", "kind": "gene", "has_registry_id": True},
        {"id": "g_noreg", "label": "UNREG_GENE", "kind": "gene", "has_registry_id": False},
        {"id": "a_badkind", "label": "CELL_TYPE", "kind": "cell_type", "has_registry_id": True},
        {"id": "g_other", "label": "OTHER_USER_GENE", "kind": "gene", "has_registry_id": True},
    ]
    links = [
        {"source": "g_low", "target": "a_badkind", "papers": [{"paper_id": "PMC_A1", "claims": [{"claim_id": "c1"}]}]},
        {"source": "g_high", "target": "g_noreg", "papers": [
            {"paper_id": "PMC_A1", "claims": [{"claim_id": "c2"}]},
            {"paper_id": "PMC_A2", "claims": [{"claim_id": "c3"}]},
        ]},
        {"source": "g_other", "target": "g_high", "papers": [{"paper_id": "PMC_B1", "claims": [{"claim_id": "c4"}]}]},
    ]
    export = {
        "contributors": {
            "contributors": [
                {"contributor": "AliceMixed", "entries": [{"paper_id": "PMC_A1"}, {"paper_id": "PMC_A2"}]},
                {"contributor": "bob", "entries": [{"paper_id": "PMC_B1"}]},
            ]
        },
        "claims_map": {"nodes": nodes, "links": links},
    }
    all_fps = web_gami.compute_all_contributor_footprints(export, max_nodes=18)
    assert all_fps["alicemixed"] == web_gami.compute_contributor_footprint("AliceMixed", export, max_nodes=18)
    assert [n["id"] for n in all_fps["alicemixed"]["nodes"]] == ["g_high", "g_low"]
    # Connect g_high and g_low on PMC_A1 to cover footprint edge filtering (f15/f16)
    links.append({"source": "g_high", "target": "g_low", "papers": [{"paper_id": "PMC_A1", "claims": [{"claim_id": "c5"}]}]})
    all_fps_with_edge = web_gami.compute_all_contributor_footprints(export, max_nodes=18)
    assert all_fps_with_edge["alicemixed"]["edges"] == [{"source": "g_high", "target": "g_low", "weight": 1}]
    assert all_fps_with_edge["bob"]["edges"] == [{"source": "g_high", "target": "g_other", "weight": 1}]
    svg_alice = web_gami.render_contributor_footprint_svg("AliceMixed", export, footprint=all_fps_with_edge["alicemixed"])
    assert "<line " in svg_alice
    assert "LONG_GENE_NAM..." in svg_alice
    assert "UNREG_GENE" not in svg_alice
    assert "CELL_TYPE" not in svg_alice
    assert "OTHER_USER_GENE" not in svg_alice

    def _bench_all_contributors(n_contrib: int) -> float:
        n_papers, n_nodes = 200, 1000
        ns = [{"id": f"gene:{i}", "label": f"G{i}", "kind": "gene", "has_registry_id": True} for i in range(n_nodes)]
        ents: dict[str, list[dict[str, str]]] = {}
        ls = []
        for p in range(n_papers):
            pid = f"PMC{p:07d}"
            ents.setdefault(f"u{p % n_contrib}", []).append({"paper_id": pid})
            for k in range(40):
                ls.append({
                    "source": f"gene:{(p * 7 + k) % n_nodes}",
                    "target": f"gene:{(p * 7 + k + 1) % n_nodes}",
                    "papers": [{"paper_id": pid, "claims": [{"claim_id": f"c{k}"}]}],
                })
        ex = {"contributors": {"contributors": [{"contributor": h, "entries": e} for h, e in ents.items()]}, "claims_map": {"nodes": ns, "links": ls}}
        t0 = time.perf_counter()
        fps = web_gami.compute_all_contributor_footprints(ex)
        for h in ents:
            out = web_gami.render_contributor_footprint_svg(h, ex, footprint=fps.get(h))
            assert 'class="footprint-svg"' in out
        return time.perf_counter() - t0

    dt_10 = _bench_all_contributors(10)
    dt_200 = _bench_all_contributors(200)
    assert dt_200 < max(dt_10 * 5.0, 0.5)
