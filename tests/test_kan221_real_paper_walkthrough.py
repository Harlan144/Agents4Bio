"""KAN-221: Real-paper interactive walkthrough (STEP 5 trial, PMC9556320, CC BY 4.0)."""

from __future__ import annotations

import html
from pathlib import Path
import re
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, stage_synth_kan129_papers  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE


pytestmark = pytest.mark.usefixtures("no_network")

from conftest import build_kan129_site


@pytest.fixture(scope="module")
def built_kan221_site(
    tmp_path_factory: pytest.TempPathFactory, views_dir: Path, synth_reg: Registry,
) -> tuple[Path, Path]:
    _, _, site_dir, spec_dir = build_kan129_site(
        tmp_path_factory, "kan221_site", views_dir, synth_reg, site_url="https://example.org",
    )
    return site_dir, spec_dir


def test_real_paper_walkthrough_content_and_attribution(built_kan221_site: tuple[Path, Path]) -> None:
    site_dir, spec_dir = built_kan221_site
    fig2_src_path = REPO_ROOT / "web" / "assets" / "pmc9556320_fig2.png"
    assert fig2_src_path.is_file()
    fig2_bytes = fig2_src_path.read_bytes()
    assert fig2_bytes[:8] == b"\x89PNG\r\n\x1a\n"
    assert (site_dir / "assets" / "pmc9556320_fig2.png").read_bytes() == fig2_bytes

    pages = (
        (site_dir / "index.html", 'src="assets/pmc9556320_fig2.png"'),
        (site_dir / "walkthrough" / "index.html", 'src="../assets/pmc9556320_fig2.png"'),
        (spec_dir / "home.html", 'src="data:image/png;base64,'),
        (spec_dir / "walkthrough.html", 'src="data:image/png;base64,'),
    )

    attribution = (
        "Excerpts, Figure 2, and Table 2 values reproduced from Garvey et al., "
        "Nature Medicine (2022), PMC9556320, CC BY 4.0."
    )
    full_authors = (
        "W. Timothy Garvey, Rachel L. Batterham, Meena Bhatta, Silvio Buscemi, "
        "Louise N. Christensen, Juan P. Frias, Esteban J\u00f3dar, Kristian Kandler, "
        "Georgia Rigas, Thomas A. Wadden & Sean Wharton"
    )
    lead_in = (
        "From 5 October 2018 to 1 February 2019, 304 participants were randomly assigned "
        "to semaglutide 2.4 mg (n = 152) or placebo (n = 152) and included in the full analysis set."
    )
    expected_tokens = (
        "nature medicine",
        "PMC9556320",
        "https://doi.org/10.1038/s41591-022-02026-4",
        "https://europepmc.org/article/PMC/PMC9556320",
        "https://creativecommons.org/licenses/by/4.0/",
        "15.2%",
        "12.6",
        "4.2 mmHg",
        "77.1%",
        "34.4%",
        "OR 5.0",
        "95% CI 3.0 to 8.4",
        "m-fig2b",
        "53.1%",
        "-56.7%",
        "-7.8%",
        "+9.6%",
        "+8.1%",
        "+1.3%",
        "HDL cholesterol",
        "C-reactive protein",
        "Systolic blood pressure",
        "step5_table2_endpoints.tsv",
        "Open as TSV",
        "wt-nm-masthead",
        "wt-hl-span wt-hl-coral",
        "wt-hl-span wt-hl-teal",
        "wt-real-figure",
        "wt-fig-img",
        "wt-fig-bbox",
        "Fig. 2b &rarr; Claim 3",
        "Claim Popup",
        "data-wt-anatomy-card",
        'data-wt-tsv-toggle',
        'data-wt-tsv-drawer',
        'data-wt-anatomy="1"',
        'data-wt-anatomy="5"',
        "wt-yaml-peek",
        'stroke-dasharray="6,4"',
        "CHEBI:167574",
        "PMC9556320.c01",
        "PMC9556320.c07",
        "PMC9556320.c02",
        "PMC9556320.c12",
        "PMC9556320.c16",
        "ENSG00000132693",
        "CHEBI:47775",
        "0.0102",
    )

    quote_1 = (
        "Based on the treatment policy estimand, the estimated mean (s.e.) change in body weight from "
        "baseline to week 104 was \u201315.2% (0.9) with semaglutide and \u20132.6% (1.1) with placebo "
        "(co-primary endpoint; estimated treatment difference (ETD) \u201312.6 percentage points, "
        "95% confidence interval (CI) \u201315.3 to \u20139.8, P < 0.0001)."
    )
    quote_2 = (
        "Semaglutide was associated with greater reductions from baseline to week 104 in waist circumference "
        "(\u201314.4 cm (0.9) with semaglutide versus \u20135.2 cm (1.2) with placebo; ETD \u20139.2 cm, "
        "95% CI \u201312.2 to \u20136.2, P < 0.0001) and systolic blood pressure (\u20135.7 mmHg (1.1) "
        "with semaglutide versus \u20131.6 (1.2) with placebo; ETD \u20134.2 mmHg, 95% CI \u20137.3 to \u20131.0; P = 0.01)."
    )

    for page, expected_img_src in pages:
        raw = page.read_text(encoding="utf-8")
        plain = html.unescape(re.sub(r"<[^>]+>", "", raw))
        assert expected_img_src in raw, f"missing expected Figure 2 src {expected_img_src!r} in {page}"
        assert attribution in plain, f"missing CC BY 4.0 attribution in {page}"
        assert full_authors in plain, f"missing full Nature Medicine author line in {page}"
        assert lead_in in plain, f"missing lead-in STEP 5 sentence in {page}"
        assert quote_1 in plain, f"missing verbatim Step 1 quote in {page}"
        assert quote_2 in plain, f"missing verbatim Step 2 quote in {page}"
        for tok in expected_tokens:
            assert tok in raw, f"missing {tok!r} in {page}"
        for stale in (
            "Vellamo",
            "Kestrelin-1",
            "Orbulin-B",
            "Palmin-2",
            "Driftin-1",
            "Compound ZV-04",
            "SYN000000",
            "52.1%",
            "OR 9.4",
            ">=15% weight-loss",
            "&ge;15% weight-loss",
            "wt-fig2b-svg",
            "wt-passage",
            "CHEBI:190448",
            "EFO:0004338",
        ):
            assert stale not in raw, f"stale placeholder token {stale!r} still present in {page}"
    for no_shard_page in (site_dir / "index.html", site_dir / "walkthrough" / "index.html", spec_dir / "home.html", spec_dir / "walkthrough.html"):
        raw = no_shard_page.read_text(encoding="utf-8")
        assert "paper/index.html?id=PMC9556320" not in raw
        assert "map/index.html?q=PMC9556320" not in raw


def test_walkthrough_emits_live_pmc9556320_links_only_when_shard_present(
    tmp_path: Path, views_dir: Path, synth_reg: Registry,
) -> None:
    papers_root = tmp_path / "papers"
    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "dist"
    spec_dir = tmp_path / "specimens"

    stage_synth_kan129_papers(tmp_path, licence="CC-BY-4.0")

    pmc_dir = papers_root / "PMC9556" / "PMC9556320"
    pmc_dir.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.3", "paper_id": "PMC9556320"}
    (pmc_dir / "paper.yaml").write_text(
        yaml.safe_dump(
            {
                **head,
                "registry_version": "2026.12.ensembl-verified-v0.2",
                "kind": "research",
                "pmcid": "PMC9556320",
                "doi": "10.1038/s41591-022-02026-4",
                "title": "Two-year effects of semaglutide in adults with overweight or obesity: the STEP 5 trial",
                "year": 2022,
                "journal": "Nature Medicine",
                "access_status": "open_access_reuse",
                "license": "CC-BY-4.0",
                "retracted": False,
                "provenance": {"contributor": "fake_alice", "agent": "fake-agent", "model": "fake-model-1"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (pmc_dir / "experiments.yaml").write_text(
        yaml.safe_dump(
            {
                **head,
                "models": [],
                "contexts": [
                    {
                        "context_id": "ctx1",
                        "taxon": "NCBITaxon:9606",
                        "anatomy": [],
                        "cell_type": [],
                        "model_system": "human_in_vivo",
                        "sex": "mixed",
                        "age_or_stage": "adults",
                    }
                ],
                "experiments": [
                    {
                        "experiment_id": "PMC9556320.e01",
                        "locator": "Results",
                        "assay": "UNRESOLVED:anthropometry",
                        "design": "randomised_controlled_trial",
                        "context_id": "ctx1",
                        "reported_n": 304,
                        "reported_unit": "patient",
                        "data_availability": {"kind": "not_deposited", "accession_or_file": None},
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (pmc_dir / "claims.yaml").write_text(
        yaml.safe_dump(
            {
                **head,
                "claims": [
                    {
                        "claim_id": "PMC9556320.c01",
                        "subject": {
                            "action": "treatment",
                            "entity": {"kind": "chemical", "id": "CHEBI:167574", "label": "semaglutide"},
                        },
                        "predicate": "decreases",
                        "object": {"kind": "measured_outcome", "label": "body weight"},
                        "direction": "decrease",
                        "comparison": {"type": "two_group", "comparator": {"label": "placebo"}},
                        "context_id": "ctx1",
                        "significance": "significant",
                        "claim_type": "quantitative_result",
                        "asserted_strength": "causal",
                        "author_certainty": "demonstrated",
                        "backed_by": ["PMC9556320.e01"],
                        "reported_stats": {"p_value": {"value": 0.0001, "relation": "below"}},
                        "rests_on": "both",
                        "locator": {"section": "Results", "quote": "FAKE quote."},
                    }
                ],
                "citations": [],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    export_site_data([DISEASE], papers_root, views_dir, exp_dir, include_share_alike=False, reg=synth_reg)
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, site_url="https://example.org", papers_root=papers_root)
    web_build.build_single_file_specimens(exp_dir, spec_dir, repo_root=REPO_ROOT, site_url="https://example.org")

    home_raw = (site_dir / "index.html").read_text(encoding="utf-8")
    assert 'href="paper/index.html?id=PMC9556320"' in home_raw
    assert 'href="map/index.html?q=PMC9556320"' in home_raw
    assert "View full 23-claim paper record" in home_raw
    assert "Search PMC9556320 on Claims map" in home_raw

    wt_raw = (site_dir / "walkthrough" / "index.html").read_text(encoding="utf-8")
    assert 'href="../paper/index.html?id=PMC9556320"' in wt_raw
    assert 'href="../map/index.html?q=PMC9556320"' in wt_raw
    assert 'href="paper/index.html?id=PMC9556320"' not in wt_raw
    assert 'href="map/index.html?q=PMC9556320"' not in wt_raw
    assert "View full 23-claim paper record" in wt_raw
    assert "Search PMC9556320 on Claims map" in wt_raw

    # Root/join worked-example renderer omits ../ when rel_prefix=""
    root_ex = web_build._render_worked_example(has_pmc9556320_shard=True, rel_prefix="")
    assert 'href="paper/index.html?id=PMC9556320"' in root_ex
    assert 'href="map/index.html?q=PMC9556320"' in root_ex
    assert 'href="../' not in root_ex

    # Single-file specimens never emit dead /paper/?id=PMC9556320 links
    for spec_path in (spec_dir / "home.html", spec_dir / "walkthrough.html"):
        spec_raw = spec_path.read_text(encoding="utf-8")
        assert "paper/index.html?id=PMC9556320" not in spec_raw
        assert "map/index.html?q=PMC9556320" not in spec_raw


def test_walkthrough_responsive_css_and_scroll_choreography() -> None:
    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    app_js = (REPO_ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")

    assert ".wt-reader-grid" in site_css
    assert ".wt-sticky-col" in site_css
    assert "position: sticky;" in site_css
    assert ".wt-hl-span" in site_css
    assert "background-size: 0% 100%;" in site_css
    assert ".wt-fig-bbox" in site_css
    assert "left: 73.6%;" in site_css
    assert "width: 26.0%;" in site_css
    assert "@media (max-width: 920px)" in site_css
    assert "@media (max-width: 640px)" in site_css

    tablet_block = site_css.split("@media (max-width: 920px)", 1)[1].split("@media (max-width: 640px)", 1)[0]
    assert ".wt-reader-grid { grid-template-columns: 1fr; }" in tablet_block
    assert ".wt-sticky-col { position: static; }" in tablet_block

    mobile_block = site_css.split("@media (max-width: 640px)", 1)[1]
    assert ".wt-anatomy-pills { grid-template-columns: 1fr; }" in mobile_block
    assert ".wt-paper-sheet" in mobile_block

    assert "IntersectionObserver" in app_js
    assert "data-wt-beat" in app_js
    assert "data-wt-tsv-toggle" in app_js
    assert "data-wt-step" in app_js
    assert "data-wt-trigger" in app_js
    assert "data-wt-anatomy-card" in app_js
    assert "77.1% vs 34.4%" in app_js
    assert "innerHTML" not in app_js
