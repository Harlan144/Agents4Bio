"""KAN-249 Part A: Topic, gene, and disease Lead Curators."""

from __future__ import annotations

import html
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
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
from ot_synth_fixture import SYNTH_DISEASE, SYNTH_GENE_A, SYNTH_GENE_B  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"


pytestmark = pytest.mark.usefixtures("no_network")

def _write_topic_entry(
    papers_root: Path,
    paper_id: str,
    contributor: str,
    *,
    gene_id: str,
    gene_label: str,
    n_claims: int = 1,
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
        "title": f"FAKE curator study {paper_id}",
        "year": 2026,
        "journal": "FAKE Journal",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {"contributor": contributor, "agent": "claude-code", "model": "claude-sonnet-4-5"},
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
            "subject": {"kind": "gene", "id": gene_id, "label": f"{gene_label}_{i + 1}" if i else gene_label},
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


def test_topic_gene_and_disease_lead_curators_and_escaping(
    tmp_path: Path, views_dir: Path, synth_reg: Registry,
) -> None:
    papers_root = tmp_path / "papers"
    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "dist"

    # alice_lead has 3 papers on SYNTH_GENE_A (>= DOMAIN_LEAD_MIN_PAPERS -> Domain Lead),
    # bob_runner has 1 paper (Co-Mapper), Harlan144 has 3 (must be omitted).
    # tie_more_claims vs tie_fewer_claims both have 1 paper on SYNTH_GENE_B (< 3 -> Top Contributor, not Domain Lead).
    entries = [
        _write_topic_entry(papers_root, "PMC0000951", "alice_lead", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", n_claims=2),
        _write_topic_entry(papers_root, "PMC0000952", "alice_lead", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", n_claims=1),
        _write_topic_entry(papers_root, "PMC0000959", "alice_lead", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", n_claims=1),
        _write_topic_entry(papers_root, "PMC0000953", "bob_runner", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", n_claims=5),
        _write_topic_entry(papers_root, "PMC0000954", "Harlan144", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", n_claims=5),
        _write_topic_entry(papers_root, "PMC0000955", "Harlan144", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", n_claims=5),
        _write_topic_entry(papers_root, "PMC0000956", "Harlan144", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", n_claims=5),
        _write_topic_entry(papers_root, "PMC0000957", "tie_more_claims", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", n_claims=3),
        _write_topic_entry(papers_root, "PMC0000958", "tie_fewer_claims", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", n_claims=1),
    ]

    for e_dir in entries:
        assert validate_entry(e_dir, reg=synth_reg) == []

    export_site_data([DISEASE], papers_root, views_dir, exp_dir, include_share_alike=False, reg=synth_reg)
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-07 15:00 UTC",
        site_url="https://agents4bio.com",
        papers_root=papers_root,
    )

    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    leads_sec = points_html.split('id="topic-leads"', 1)[1].split("</section>", 1)[0]
    assert "Harlan144" not in leads_sec
    assert "#1 Domain Lead" in leads_sec
    assert "#1 Top Contributor" in leads_sec
    assert "#2 Co-Mapper" in leads_sec
    assert "alice_lead" in leads_sec
    assert "bob_runner" in leads_sec
    assert "tie_more_claims" in leads_sec
    assert leads_sec.index("#1 Domain Lead") < leads_sec.index("#2 Co-Mapper")
    assert leads_sec.index("alice_lead") < leads_sec.index("bob_runner")
    assert leads_sec.index("tie_more_claims") < leads_sec.index("tie_fewer_claims")
    assert 'class="topic-role-pill is-lead">#1 Domain Lead</span>' in leads_sec
    assert 'class="topic-role-pill is-lead">#1 Top Contributor</span>' not in leads_sec
    # Verified Maintainer must NOT be awarded prematurely as a pill/badge before KAN-248 lands.
    assert ">Verified Maintainer<" not in leads_sec

    # Rank #1 contributor with < DOMAIN_LEAD_MIN_PAPERS (3) gets no Domain Lead award, hero pill, or badge text.
    tie_html = (site_dir / "contributors" / "tie_more_claims" / "index.html").read_text(encoding="utf-8")
    assert "is-domain-lead" not in tie_html
    assert "Domain Lead:" not in tie_html.split('class="contrib-badge-preview"', 1)[1].split("</span>", 1)[0]
    assert re.search(r'<article class="award-card is-locked">(?:(?!</article>).)*?Domain Lead(?:(?!</article>).)*?</article>', tie_html, re.S) is not None

    # Contributor profile shows led topics + copy-paste command
    alice_html = (site_dir / "contributors" / "alice_lead" / "index.html").read_text(encoding="utf-8")
    assert 'id="focus-topics"' in alice_html
    assert "Topics &amp; genes leading on" in alice_html
    focus_sec = alice_html.split('id="focus-topics"', 1)[1].split("</section>", 1)[0]
    alice_cmds = [html.unescape(v) for v in re.findall(r'data-copy-text="([^"]*)"', focus_sec)]
    assert alice_cmds and all(shlex.split(c)[:2] == ["a4b", "find-papers"] for c in alice_cmds)

    # Desk disease card shows Domain Lead strip cleanly
    desk_html = (site_dir / "desk" / "index.html").read_text(encoding="utf-8")
    assert "disease-curators-strip" in desk_html
    assert "#1 Domain Lead:" in desk_html
    assert "alice_lead" in desk_html

    # Direct sanitizer/escaping on adversarial topic labels and handles (/points/ + profile + desk)
    cmd_ctrl = web_gami.format_find_papers_command("A\nB\tC")
    assert "\n" not in cmd_ctrl and "\t" not in cmd_ctrl
    assert cmd_ctrl == "a4b find-papers 'A B C'"
    cmd = web_gami.format_find_papers_command('gene "TP53"\n<script>alert(1)</script>')
    assert "\n" not in cmd
    assert cmd == "a4b find-papers 'gene \"TP53\" <script>alert(1)</script>'"
    cmd_ctrl = web_gami.format_find_papers_command("A\x1b[31mB")
    assert not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cmd_ctrl)

    bad_label = 'X<script>alert(1)</script>"\''
    bad_handle = 'evil"><img src=x onerror=alert(1)>'
    synth_export = {
        "contributors": {"contributors": [{"contributor": bad_handle, "entries": [{"paper_id": "PMC1"}]}]},
        "claims_map": {
            "nodes": [
                {"id": "n_ok", "label": bad_label, "kind": "gene", "key": "HGNC:1", "has_registry_id": True},
                {"id": "n_unres", "label": "UNRESOLVED_TOPIC", "kind": "gene", "key": "", "has_registry_id": False},
            ],
            "links": [
                {"source": "n_ok", "target": "n_unres", "papers": [{"paper_id": "PMC1", "claims": [{"claim_id": "c1"}]}]},
            ],
        },
    }
    leads = web_gami.compute_topic_lead_curators(synth_export)
    assert "n_ok" in leads["by_topic_id"]
    assert "n_unres" not in leads["by_topic_id"]

    points_synth = web_gami.render_topic_leads_section(leads, render_contributor_link=lambda h: web_gami._esc(h))
    assert "<script>" not in points_synth
    assert "<img " not in points_synth
    assert "&lt;script&gt;" in points_synth
    assert 'data-copy-text="a4b find-papers ' in points_synth

    profile_synth = web_gami.render_contributor_topics_section(bad_handle, leads)
    assert "<img " not in profile_synth
    assert "<script>" not in profile_synth
    assert "&lt;img " in profile_synth

    rendered_html = web_gami.render_disease_lead_curators_strip(
        "MONDO:9999999",
        'Bad "name"\n<script>',
        {"by_disease_id": {}},
        render_contributor_link=lambda h: h,
    )
    assert "<script>" not in rendered_html
    assert "&lt;script&gt;" in rendered_html


def test_find_papers_command_is_shell_safe_against_expansions_and_quotes(tmp_path: Path) -> None:
    labels = [
        "G$(touch CANARY_1)",
        "G`touch CANARY_2`",
        "home $HOME x",
        "ends in backslash\\",
        'tail\\"',
        "semi; touch CANARY_3",
    ]
    for label in labels:
        cmd = web_gami.format_find_papers_command(label)
        assert "\n" not in cmd and "\r" not in cmd
        with tempfile.TemporaryDirectory(dir=tmp_path) as sub:
            out = Path(sub) / "argv.bin"
            script = 'a4b(){ printf "%s\\0" "$@" > "$A4B_OUT"; }\n' + cmd + "\n"
            res = subprocess.run(
                ["bash", "-c", script],
                cwd=sub,
                env={"PATH": "/usr/bin:/bin", "A4B_OUT": str(out), "HOME": str(sub)},
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode == 0, f"failed for {label!r}: {res.stderr}"
            assert not any(Path(sub).glob("CANARY_*")), f"command executed side effect for {label!r}"
            parts = out.read_bytes().split(b"\x00")[:-1]
            assert parts == [b"find-papers", label.encode("utf-8")]


def test_compute_topic_lead_curators_scales_linearly_with_topic_nodes() -> None:
    def _run_case(n_nodes: int) -> float:
        nodes = [{"id": f"g{i}", "label": f"G{i}", "kind": "gene", "key": f"HGNC:{i}", "has_registry_id": True} for i in range(n_nodes)]
        links = [
            {"source": f"g{i % n_nodes}", "target": f"g{(i + 1) % n_nodes}", "papers": [{"paper_id": "PMC1", "claims": [{"claim_id": "c1"}]}]}
            for i in range(4000)
        ]
        export = {"contributors": {"contributors": [{"contributor": "alice", "entries": [{"paper_id": "PMC1"}]}]}, "claims_map": {"nodes": nodes, "links": links}}
        t0 = time.perf_counter()
        out = web_gami.compute_topic_lead_curators(export, max_topics_per_contributor=5)
        dt = time.perf_counter() - t0
        assert len(out["top_topics"]) == min(n_nodes, 4001)
        return dt

    t_small = _run_case(500)
    t_large = _run_case(10000)
    assert t_large < max(t_small * 8.0, 0.5), f"expected near-linear scaling: small={t_small:.3f}s large={t_large:.3f}s"
