"""KAN-199 + KAN-229: verified `+ Data` and `+ Data (Reproduced)` depth badges in web/build.py."""

from __future__ import annotations

from pathlib import Path
import re
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.data_tables import (  # noqa: E402
    DATA_SCHEMA_VERSION,
    canonical_json_sha256,
    ingest_table,
    reproduce_data_entry,
)
from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE  # noqa: E402
import web.build as web_build  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
HUMAN = "NCBITaxon:9606"


pytestmark = pytest.mark.usefixtures("no_network")

@pytest.fixture(scope="module")
def reg(synth_reg: Registry) -> Registry:
    return synth_reg

@pytest.fixture(scope="module")
def views(views_dir: Path) -> Path:
    return views_dir

from conftest import write_paper_entry


def _write_v03_paper(
    papers_root: Path,
    paper_id: str,
    *,
    contributor: str,
    rests_on: str,
) -> Path:
    exp_doc = {
        "experiment_id": "exp1",
        "locator": "Results",
        "assay": "EFO:0008896",
        "design": "controlled_laboratory_experiment",
        "context_id": "ctx1",
        "reported_n": 6,
        "reported_unit": "donor",
        "data_availability": {"kind": "supplementary_table", "accession_or_file": "TableS1.tsv"},
    }
    ctx_doc = {
        "context_id": "ctx1",
        "taxon": HUMAN,
        "anatomy": [],
        "cell_type": [],
        "model_system": "human_in_vivo",
        "sex": "not_reported",
        "age_or_stage": "not_reported",
        "disease_state": None,
    }
    return write_paper_entry(
        papers_root, paper_id, schema_version="0.3", contributor=contributor, agent="codex", model="gpt-5",
        title=f"FAKE study {paper_id}", year=2025, include_doi=False,
        contexts_override=[ctx_doc], experiments_override=[exp_doc],
        claims_override=[{
            "claim_id": f"{paper_id}.c01",
            "subject": {"kind": "gene", "id": "ENSG00000165699", "label": "TSC1"},
            "predicate": "differs_between",
            "object": {"kind": "disease", "id": SYNTH_DISEASE, "label": "tuberous sclerosis"},
            "direction": "increase",
            "comparison": {"type": "two_group", "comparator": {"label": "FAKE_HEALTHY_GROUP"}},
            "context_id": "ctx1",
            "significance": "significant",
            "claim_type": "quantitative_result",
            "asserted_strength": "associational",
            "author_certainty": "demonstrated",
            "backed_by": ["exp1"],
            "rests_on": rests_on,
            "locator": {"section": "Figure 1" if rests_on in ("figure", "both") else "Results"},
        }],
    )


def _attach_data_yaml(pdir: Path, paper_id: str, tsv_path: Path, *, contributor: str, contributor_id: int) -> None:
    spec = {
        "table_id": "TableS1_DE",
        "context_id": "ctx1",
        "experiment_id": "exp1",
        "taxon": HUMAN,
        "feature_namespace": "gene_symbol",
        "source": {
            "kind": "pmc_supplement",
            "source_uri": f"https://pmc-oa-opendata.s3.amazonaws.com/{paper_id}.1/TableS1.tsv",
            "supplement_filename": "TableS1.tsv",
            "repository": None,
            "accession": None,
            "listed_in_section": None,
            "archive_member": None,
            "sheet": None,
            "cell_range": None,
            "encoding": "utf-8",
            "decimal_separator": ".",
        },
        "columns": {
            "feature": "gene",
            "effect_metric": "log2FC",
            "effect_value": "log2FoldChange",
            "se": None,
            "p_value": "pvalue",
            "p_adjust": "padj",
            "author_hit_flag": None,
        },
        "row_filters": {"drop_blank_feature": True, "duplicate_feature_policy": "error"},
        "low_mapping_reason": None,
    }
    fmap = {"TSC1": "ENSG00000165699"}
    rec = ingest_table(spec, tsv_path, feature_map=fmap)
    doc = {
        "data_schema_version": DATA_SCHEMA_VERSION,
        "paper_id": paper_id,
        "a4b_version": "0.1.0",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "environment": {"python": "3.13.5", "pandas": None, "openpyxl": None, "numpy": None},
        "provenance": {
            "contributor": contributor,
            "contributor_id": contributor_id,
            "agent": "codex",
            "model": "gpt-5",
            "submitted_at": "2026-12-06T00:00:00Z",
        },
        "skipped_method_performance_claims": 0,
        "tables": [rec],
    }
    (pdir / "data.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def test_verified_data_and_reproduced_depth_badges(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers = tmp_path / "papers"
    tsv = tmp_path / "TableS1.tsv"
    tsv.write_text("gene\tlog2FoldChange\tpvalue\tpadj\nTSC1\t1.50\t1e-6\t1e-4\n", encoding="utf-8")

    # 1. Text only (no data.yaml)
    _write_v03_paper(papers, "PMC0000901", contributor="fakealpha", rests_on="text")

    # 2. Text + Figures + verified data.yaml (not_yet_reproduced -> Text + Figures + Data)
    p902 = _write_v03_paper(papers, "PMC0000902", contributor="fakebeta", rests_on="both")
    _attach_data_yaml(p902, "PMC0000902", tsv, contributor="fakebeta", contributor_id=1002)

    # 3. Text + Figures + reproduced data.yaml -> Text + Figures + Data (Reproduced)
    p903 = _write_v03_paper(papers, "PMC0000903", contributor="fakegamma", rests_on="both")
    _attach_data_yaml(p903, "PMC0000903", tsv, contributor="fakegamma", contributor_id=1003)
    reproduce_data_entry(
        p903,
        contributor="fakeverifier",
        contributor_id=1004,
        agent="claude-code",
        model="claude-opus-4-6",
        table_files={"TableS1_DE": tsv},
        feature_map={"TSC1": "ENSG00000165699"},
        reproduced_at="2026-12-06T01:00:00Z",
    )

    # 4. Tampered data.yaml must NOT get a + Data badge
    p904 = _write_v03_paper(papers, "PMC0000904", contributor="fakedelta", rests_on="both")
    _attach_data_yaml(p904, "PMC0000904", tsv, contributor="fakedelta", contributor_id=1005)
    bad = yaml.safe_load((p904 / "data.yaml").read_text(encoding="utf-8"))
    bad["tables"][0]["output_fingerprint"]["top_unclaimed_sha256"] = canonical_json_sha256({"tampered": True})
    (p904 / "data.yaml").write_text(yaml.safe_dump(bad, sort_keys=False), encoding="utf-8")

    # 5. Disputed reproduction (output mismatch) must NOT get a + Data badge
    p905 = _write_v03_paper(papers, "PMC0000905", contributor="fakeepsilon", rests_on="both")
    _attach_data_yaml(p905, "PMC0000905", tsv, contributor="fakeepsilon", contributor_id=1006)
    reproduce_data_entry(
        p905,
        contributor="fakeverifier2",
        contributor_id=1007,
        agent="codex",
        model="gpt-5",
        table_files={"TableS1_DE": tsv},
        feature_map={"TSC1": "ENSG00000999999"},
        reproduced_at="2026-12-06T02:00:00Z",
    )

    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "dist"
    export_site_data(
        disease_ids=[SYNTH_DISEASE],
        papers_root=papers,
        views_dir=views,
        out_dir=exp_dir,
        reg=reg,
    )
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, papers_root=papers)

    papers_html = (site_dir / "papers" / "index.html").read_text(encoding="utf-8")
    assert '<span class="depth-badge is-text">Text</span>' in papers_html
    assert '<span class="depth-badge is-data">Text + Figures + Data</span>' in papers_html
    assert '<span class="depth-badge is-data-reproduced">Text + Figures + Data (Reproduced)</span>' in papers_html
    # p904 (tampered) and p905 (disputed) fell back to Text + Figures
    assert papers_html.count('<span class="depth-badge is-figures">Text + Figures</span>') == 2
    assert "PMC0000904 (data.yaml)" in papers_html
    assert "1 + Data (Reproduced) &middot; 1 + Data &middot; 2 Text + Figures &middot; 1 Text" in papers_html

    # Close Reader award still counts papers whose depth includes both Figures and + Data
    beta_html = (site_dir / "contributors" / "fakebeta" / "index.html").read_text(encoding="utf-8")
    assert re.search(r'<article class="award-card is-earned">.*?Close Reader.*?</article>', beta_html, re.S) is not None


def test_check_paper_allows_valid_stage1_data_and_reproductions_and_refuses_tampering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import a4b.check_paper as check_paper
    import a4b.paper_check_v02 as paper_check_v02

    monkeypatch.setattr(paper_check_v02, "main", lambda argv: 0)
    papers = tmp_path / "papers"
    tsv = tmp_path / "TableS1.tsv"
    tsv.write_text("gene\tlog2FoldChange\tpvalue\tpadj\nTSC1\t1.50\t1e-6\t1e-4\n", encoding="utf-8")

    p1 = _write_v03_paper(papers, "PMC0000910", contributor="fakealpha", rests_on="both")
    _attach_data_yaml(p1, "PMC0000910", tsv, contributor="fakealpha", contributor_id=1010)
    reproduce_data_entry(
        p1,
        contributor="fakeverifier",
        contributor_id=1011,
        agent="claude-code",
        model="claude-opus-4-6",
        table_files={"TableS1_DE": tsv},
        feature_map={"TSC1": "ENSG00000165699"},
        reproduced_at="2026-12-06T01:00:00Z",
    )
    assert check_paper.main([str(p1), "--no-fetch"]) == 0

    # Tampered data.yaml fails check-paper cleanly (exit 1)
    bad = yaml.safe_load((p1 / "data.yaml").read_text(encoding="utf-8"))
    bad["tables"][0]["output_fingerprint"]["top_unclaimed_sha256"] = canonical_json_sha256({"tampered": True})
    (p1 / "data.yaml").write_text(yaml.safe_dump(bad, sort_keys=False), encoding="utf-8")
    assert check_paper.main([str(p1), "--no-fetch"]) == 1

    # Non-.yaml junk or symlink inside reproductions/ is refused
    p2 = _write_v03_paper(papers, "PMC0000911", contributor="fakebeta", rests_on="both")
    _attach_data_yaml(p2, "PMC0000911", tsv, contributor="fakebeta", contributor_id=1012)
    (p2 / "reproductions").mkdir()
    (p2 / "reproductions" / "notes.txt").write_text("junk\n", encoding="utf-8")
    assert check_paper.main([str(p2), "--no-fetch"]) == 1

    # reproductions/ without data.yaml is refused
    p3 = _write_v03_paper(papers, "PMC0000912", contributor="fakegamma", rests_on="both")
    (p3 / "reproductions").mkdir()
    assert check_paper.main([str(p3), "--no-fetch"]) == 1

    # symlink inside reproductions/ is refused
    p4 = _write_v03_paper(papers, "PMC0000913", contributor="fakedelta", rests_on="both")
    _attach_data_yaml(p4, "PMC0000913", tsv, contributor="fakedelta", contributor_id=1013)
    (p4 / "reproductions").mkdir()
    (p4 / "reproductions" / "fake.yaml").symlink_to(p4 / "data.yaml")
    assert check_paper.main([str(p4), "--no-fetch"]) == 1
