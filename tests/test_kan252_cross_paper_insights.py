"""KAN-252: Single-pass cross-paper insights (unique, corroborated, and tension links) on profiles and /points/."""

from __future__ import annotations

from pathlib import Path
import re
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
from ot_synth_fixture import (  # noqa: E402
    SYNTH_DISEASE,
    SYNTH_GENE_A,
    SYNTH_GENE_B,
    SYNTH_GENE_C,
    SYNTH_GENE_D,
)

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"


pytestmark = pytest.mark.usefixtures("no_network")

def test_cross_paper_insights_classification_escaping_and_peers() -> None:
    export = {
        "contributors": {
            "contributors": [
                {"contributor": "alice<img src=x>", "entries": [{"paper_id": "PMC1<t>"}, {"paper_id": "PMC2"}]},
                {"contributor": "bob", "entries": [{"paper_id": "PMC3"}, {"paper_id": "PMC4"}]},
            ]
        },
        "claims_map": {
            "nodes": [
                {"id": "g1", "label": "TP53<script>alert(1)</script>"},
                {"id": "d1", "label": "Tuberous sclerosis<img>" + ("X" * 100)},
                {"id": "g2", "label": "TSC2"},
                {"id": "g3", "label": "SOLO_GENE"},
                {"id": "g4", "label": "NOT_STATED_GENE"},
                {"id": "g5", "label": "DISTINCT_PAPER_GENE"},
            ],
            "links": [
                # Differing substantive directions across papers: alice (PMC1 increase) vs bob (PMC3 decrease)
                {
                    "key": "L_TENSION",
                    "source": "g1",
                    "target": "d1",
                    "predicate_family_label": "regulates<script>",
                    "directions": ["decrease", "increase<bad>"],
                    "directions_agree": False,
                    "status": "edge",
                    "independence_rule": "different_datasets",
                    "n_papers": 2,
                    "n_claims": 2,
                    "papers": [
                        {"paper_id": "PMC1<t>", "claims": [{"claim_id": "c1", "direction": "increase"}]},
                        {"paper_id": "PMC3", "claims": [{"claim_id": "c2", "direction": "decrease"}]},
                    ],
                },
                # Multi-paper independent datasets: alice (PMC2) + bob (PMC4) both increase
                {
                    "key": "L_CORR",
                    "source": "g2",
                    "target": "d1",
                    "predicate_family_label": "differs between",
                    "directions": ["increase"],
                    "directions_agree": True,
                    "status": "edge",
                    "independence_rule": "different_datasets",
                    "n_papers": 2,
                    "n_claims": 3,
                    "papers": [
                        {"paper_id": "PMC2", "claims": [{"claim_id": "c3"}]},
                        {"paper_id": "PMC4", "claims": [{"claim_id": "c4"}, {"claim_id": "c5"}]},
                    ],
                },
                # Multi-paper distinct papers (different_paper_ids must NOT say "independent datasets")
                {
                    "key": "L_DISTINCT",
                    "source": "g5",
                    "target": "d1",
                    "predicate_family_label": "differs between",
                    "directions": ["increase"],
                    "directions_agree": True,
                    "status": "edge",
                    "independence_rule": "different_paper_ids",
                    "n_papers": 2,
                    "n_claims": 2,
                    "papers": [
                        {"paper_id": "PMC2", "claims": [{"claim_id": "c8", "direction": "increase"}]},
                        {"paper_id": "PMC4", "claims": [{"claim_id": "c9", "direction": "increase"}]},
                    ],
                },
                # increase vs not_stated is NOT differing substantive direction -> goes into 2+ papers, not differing
                {
                    "key": "L_NOT_STATED",
                    "source": "g4",
                    "target": "d1",
                    "predicate_family_label": "differs between",
                    "directions": ["increase", "not_stated"],
                    "directions_agree": False,
                    "status": "claim",
                    "independence_rule": "different_paper_ids",
                    "n_papers": 2,
                    "n_claims": 2,
                    "papers": [
                        {"paper_id": "PMC1<t>", "claims": [{"claim_id": "c6", "direction": "increase"}]},
                        {"paper_id": "PMC3", "claims": [{"claim_id": "c7", "direction": "not_stated"}]},
                    ],
                },
                # Single-paper link: alice only
                {
                    "key": "L_UNIQ",
                    "source": "g3",
                    "target": "d1",
                    "predicate_family_label": "differs between",
                    "directions": ["decrease"],
                    "directions_agree": True,
                    "status": "claim",
                    "n_papers": 1,
                    "n_claims": 1,
                    "papers": [{"paper_id": "PMC1<t>", "claims": [{"claim_id": "c10"}]}],
                },
            ],
        },
    }
    res = web_gami.compute_cross_paper_insights(export)
    g = res["global"]
    assert g["unique_count"] == 1
    assert g["corroborated_count"] == 3
    assert g["tension_count"] == 1
    assert g["tensions"][0]["key"] == "L_TENSION"
    assert g["corroborated"][0]["independent"] is True

    alice = res["by_contributor_cf"]["alice<img src=x>"]
    assert alice["unique_count"] == 1
    assert alice["corroborated_count"] == 3
    assert alice["tension_count"] == 1
    assert alice["peers_count"] == 1

    prof_html = web_gami.render_contributor_insights_section(
        "alice<img src=x>",
        alice,
        top_topic_label="TSC2<script>" + ("Y" * 100),
        top_topic_cmd="a4b find-papers 'TSC2<x>\"y'",
    )
    assert 'id="cross-paper-insights"' in prof_html
    assert "Cross-paper link overlap" in prof_html
    assert "declared claims, not yet reviewed" in prof_html
    assert "Directions differ (declared, not reviewed) (1)" in prof_html
    assert "Mapped by 2+ papers (3)" in prof_html
    assert "Single-paper links (1)" in prof_html
    assert "<script>" not in prof_html
    assert "<img " not in prof_html and "<img>" not in prof_html
    assert "Tuberous sclerosis&lt;img&gt;" in prof_html
    assert "<bad>" not in prof_html
    assert "<t>" not in prof_html
    assert "TP53&lt;script&gt;alert(1)&lt;/script&gt;" in prof_html
    assert "regulates&lt;script&gt;" in prof_html
    assert "PMC1&lt;t&gt;" in prof_html
    assert "independent datasets" in prof_html
    assert "distinct papers" in prof_html
    assert ("Y" * 80) not in prof_html
    assert ("X" * 95) not in prof_html
    assert "..." in prof_html
    assert "<strong>1</strong> other contributor" in prof_html
    assert 'data-copy-text="a4b find-papers &#x27;TSC2&lt;x&gt;&quot;y&#x27;"' in prof_html
    assert not re.search(r"confirm|corroborat|tension|contradict|discover|reveal", prof_html, re.I)

    points_html = web_gami.render_notable_cross_paper_section(g)
    assert 'id="cross-paper-findings"' in points_html
    assert "Multi-paper link overlap" in points_html
    assert "declared, not yet reviewed" in points_html
    assert "<script>" not in points_html
    assert "<img>" not in points_html
    assert "Tuberous sclerosis&lt;img&gt;" in points_html
    assert not re.search(r"confirm|corroborat|tension|contradict|discover|reveal", points_html, re.I)

    # Without any different_datasets link, "independent datasets" never appears for different_paper_ids alone.
    only_pid_res = web_gami.compute_cross_paper_insights(
        {
            "contributors": export["contributors"],
            "claims_map": {"nodes": export["claims_map"]["nodes"], "links": [export["claims_map"]["links"][2]]},
        }
    )
    assert "independent datasets" not in web_gami.render_notable_cross_paper_section(only_pid_res["global"])
    assert "distinct papers" in web_gami.render_notable_cross_paper_section(only_pid_res["global"])

    empty = web_gami.compute_cross_paper_insights(None)
    assert empty == {
        "global": {"unique_count": 0, "corroborated_count": 0, "tension_count": 0, "tensions": [], "corroborated": []},
        "by_contributor_cf": {},
    }
    assert web_gami.render_contributor_insights_section("nobody", None) == ""
    assert web_gami.render_notable_cross_paper_section(empty["global"]) == ""


def test_cross_paper_insights_linear_in_links_across_many_contributors() -> None:
    def _bench(n_contrib: int) -> float:
        n_papers, n_nodes = 200, 600
        nodes = [{"id": f"g:{i}", "label": f"GENE_{i}"} for i in range(n_nodes)]
        ents: dict[str, list[dict[str, str]]] = {}
        for p in range(n_papers):
            ents.setdefault(f"u{p % n_contrib}", []).append({"paper_id": f"PMC{p:07d}"})
        links = [
            {
                "key": f"k{i}",
                "source": f"g:{i % n_nodes}",
                "target": f"g:{(i + 1) % n_nodes}",
                "predicate_family_label": "differs between",
                "directions": ["increase", "decrease"] if i % 5 == 0 else ["increase"],
                "directions_agree": (i % 5 != 0),
                "n_papers": 2 if i % 3 == 0 else 1,
                "n_claims": 2 if i % 3 == 0 else 1,
                "papers": (
                    [{"paper_id": f"PMC{i % n_papers:07d}"}, {"paper_id": f"PMC{(i + 1) % n_papers:07d}"}]
                    if i % 3 == 0
                    else [{"paper_id": f"PMC{i % n_papers:07d}"}]
                ),
            }
            for i in range(12_000)
        ]
        ex = {"contributors": {"contributors": [{"contributor": h, "entries": e} for h, e in ents.items()]},
              "claims_map": {"nodes": nodes, "links": links}}
        t0 = time.perf_counter()
        out = web_gami.compute_cross_paper_insights(ex)
        dt = time.perf_counter() - t0
        assert len(out["by_contributor_cf"]) == n_contrib
        return dt

    dt_10 = _bench(10)
    dt_200 = _bench(200)
    assert dt_200 < max(dt_10 * 4.0, 0.5)


def test_cross_paper_insights_render_on_profile_and_points_only(
    tmp_path: Path, views_dir: Path, synth_reg: Registry,
) -> None:
    papers = tmp_path / "papers"
    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "dist"

    def _stage(pid: str, contributor: str, claims_spec: list[tuple[str, str]]) -> None:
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
                "title": f"FAKE cross-paper study {pid}",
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
        claims = [
            {
                "claim_id": f"c{idx + 1:02d}",
                "subject": {"kind": "gene", "id": gene_id, "label": gene_id},
                "predicate": "differs_between",
                "object": {"kind": "disease", "id": DISEASE, "label": "synthetic fixture condition A"},
                "direction": direction,
                "comparison": {"type": "two_group", "comparator": {"label": "FAKE_CONTROL"}},
                "context_id": "ctx1",
                "significance": "not_reported",
                "claim_type": "qualitative_result",
                "asserted_strength": "associational",
                "author_certainty": "demonstrated",
                "backed_by": ["exp1"],
                "rests_on": "text",
                "locator": {"section": "Results"},
            }
            for idx, (gene_id, direction) in enumerate(claims_spec)
        ]
        (dest / "claims.yaml").write_text(yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False), encoding="utf-8")

    # Alice needs 3+ papers on an entity to earn Domain Lead; Bob has 1 paper -> locked.
    _stage("PMC0000801", "insight_alice", [(SYNTH_GENE_A, "increase"), (SYNTH_GENE_B, "increase"), (SYNTH_GENE_C, "increase"), (SYNTH_GENE_D, "increase")])
    _stage("PMC0000803", "insight_alice", [(SYNTH_GENE_C, "increase")])
    _stage("PMC0000804", "insight_alice", [(SYNTH_GENE_C, "increase")])
    _stage("PMC0000802", "insight_bob", [(SYNTH_GENE_A, "decrease"), (SYNTH_GENE_B, "increase")])

    for pid in ("PMC0000801", "PMC0000802", "PMC0000803", "PMC0000804"):
        assert validate_entry(papers / pid[:7] / pid, reg=synth_reg) == []

    export_site_data([DISEASE], papers, views_dir, exp_dir, include_share_alike=False, reg=synth_reg)
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-07 18:00 UTC",
        site_url="https://agents4bio.com",
        papers_root=papers,
    )

    alice_html = (site_dir / "contributors" / "insight_alice" / "index.html").read_text(encoding="utf-8")
    assert 'id="cross-paper-insights"' in alice_html
    assert "Cross-paper link overlap" in alice_html
    assert "Directions differ (declared, not reviewed) (1)" in alice_html
    assert "Mapped by 2+ papers (2)" in alice_html
    assert "Single-paper links (1)" in alice_html
    assert 'class="contrib-rank-badge is-domain-lead">Domain Lead:' in alice_html
    assert "Domain Lead:" in alice_html.split('class="contrib-badge-preview"', 1)[1].split("</span>", 1)[0]
    assert re.search(r'<article class="award-card is-earned">(?:(?!</article>).)*?Domain Lead(?:(?!</article>).)*?</article>', alice_html, re.S) is not None

    bob_html = (site_dir / "contributors" / "insight_bob" / "index.html").read_text(encoding="utf-8")
    assert "is-domain-lead" not in bob_html
    assert re.search(r'<article class="award-card is-locked">(?:(?!</article>).)*?Domain Lead(?:(?!</article>).)*?</article>', bob_html, re.S) is not None

    # Hostile Domain Lead label is HTML-escaped in hero pill/award and CommonMark-escaped (including < and >) in badge
    hostile_hero = web_build._render_contributor_hero(
        "alice", 3, 5, 35, "https://agents4bio.com/contributors/alice/",
        rank=1, total_contributors=4, led_domains=['TP53<script>[bad](url)'],
    )
    assert "<script>" not in hostile_hero
    assert "Domain Lead: TP53&lt;script&gt;[bad](url)" in hostile_hero
    assert "Domain Lead: TP53\\&lt;script\\&gt;\\[bad\\]\\(url\\)" in hostile_hero
    # Direct award card status also HTML-escapes <script>
    hostile_aw = next(
        a for a in web_build._contributor_awards(3, 35, 1, led_domains=["X<script>"]) if a["key"] == "domain_lead"
    )
    assert "<script>" not in web_build.e(hostile_aw["status"])

    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    assert 'id="cross-paper-findings"' in points_html
    assert "Multi-paper link overlap" in points_html
    assert re.search(r"2 mapped by 2\+ papers\s+&middot;\s+1 with differing directions\s+&middot;\s+1 single-paper", points_html)

    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    assert 'id="cross-paper-insights"' not in home_html
    assert 'id="cross-paper-findings"' not in home_html
