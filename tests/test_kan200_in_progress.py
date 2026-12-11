"""KAN-200: scheduled count of open non-stale draft PRs and homepage rendering."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import scripts.count_in_progress_prs as cip  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, stage_synth_kan129_papers  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
PAPERS_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan129_papers"
DISEASE = SYNTH_DISEASE
PID = "PMC9900129"
HOSTILE = "<img src=x onerror=alert(1)><script>alert(2)</script>"


pytestmark = pytest.mark.usefixtures("no_network")

@pytest.fixture(scope="module")
def export_fixture(
    tmp_path_factory: pytest.TempPathFactory, views_dir_open_core: Path, synth_reg: Registry,
) -> Path:
    base = tmp_path_factory.mktemp("kan200_export")
    papers_root = base / "papers"
    exp_dir = base / "export"

    stage_synth_kan129_papers(base, licence="CC-BY-4.0")

    export_site_data([DISEASE], papers_root, views_dir_open_core, exp_dir, include_share_alike=False, reg=synth_reg)
    return exp_dir


def test_count_in_progress_filters_stale_drafts_and_non_drafts() -> None:
    now = datetime(2026, 12, 4, 22, 0, 0, tzinfo=timezone.utc)
    pulls = [
        {"number": 1, "state": "open", "draft": True, "updated_at": "2026-12-04T21:30:00Z"},
        {"number": 2, "state": "open", "draft": True, "updated_at": "2026-12-04T16:00:00Z"},  # exact 6h boundary
        {"number": 3, "state": "open", "draft": True, "updated_at": "2026-12-04T15:59:59Z"},  # stale (>6h)
        {"number": 4, "state": "open", "draft": False, "updated_at": "2026-12-04T21:55:00Z"},  # ready PR
        {"number": 5, "state": "closed", "draft": True, "updated_at": "2026-12-04T21:59:00Z"},  # closed ignored
    ]
    drafts, open_prs = cip.count_in_progress_pulls(pulls, stale_draft_hours=6.0, now=now)
    assert drafts == 2
    assert open_prs == 4


def test_fetch_pagination_link_header_fallback_and_empty() -> None:
    now = datetime(2026, 12, 4, 22, 0, 0, tzinfo=timezone.utc)
    seen_urls: list[str] = []
    seen_auth: list[str | None] = []

    def fake_link_fetcher(url: str, headers: dict[str, str], timeout: float):
        seen_urls.append(url)
        seen_auth.append(headers.get("Authorization"))
        if url.endswith("page=1"):
            return (
                [{"state": "open", "draft": True, "updated_at": "2026-12-04T21:00:00Z"}],
                '<https://api.github.com/repos/org/repo/pulls?state=open&per_page=1&page=2>; rel="next"',
            )
        return (
            [{"state": "open", "draft": False, "updated_at": "2026-12-04T21:00:00Z"}],
            '<https://api.github.com/repos/org/repo/pulls?state=open&per_page=1&page=1>; rel="prev"',
        )

    summary = cip.build_in_progress_summary(
        "org/repo",
        token="tok-123",
        per_page=1,
        now=now,
        fetcher=fake_link_fetcher,
    )
    assert len(seen_urls) == 2
    assert seen_auth == ["Bearer tok-123", "Bearer tok-123"]
    assert summary == {
        "status": "ok",
        "repo": "org/repo",
        "in_progress_drafts": 1,
        "open_prs": 2,
        "stale_draft_hours": 6.0,
        "checked_at": "2026-12-04T22:00:00Z",
    }

    # Fallback pagination without Link header + empty list handling
    page_calls: list[str] = []

    def fake_no_link_fetcher(url: str, headers: dict[str, str], timeout: float):
        page_calls.append(url)
        if url.endswith("&page=1"):
            return ([{"state": "open", "draft": True, "updated_at": "2026-12-04T21:45:00Z"}], None)
        if url.endswith("&page=2"):
            return ([], None)
        raise AssertionError(f"unexpected URL {url}")

    summary_p2 = cip.build_in_progress_summary("org/repo", per_page=1, now=now, fetcher=fake_no_link_fetcher)
    assert len(page_calls) == 2
    assert summary_p2["in_progress_drafts"] == 1
    assert summary_p2["open_prs"] == 1

    empty_summary = cip.build_in_progress_summary(
        "org/repo",
        now=now,
        fetcher=lambda _u, _h, _t: ([], None),
    )
    assert empty_summary["in_progress_drafts"] == 0
    assert empty_summary["open_prs"] == 0


def test_count_script_fails_loudly_and_handles_allow_api_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_get(*args: object, **kwargs: object):
        raise cip.GitHubApiError("simulated 503")

    monkeypatch.setattr(cip, "_default_get_json", failing_get)

    out_fail = tmp_path / "fail.json"
    with pytest.raises(cip.GitHubApiError, match="simulated 503"):
        cip.main(["--repo", "Harlan144/Agents4Bio", "--out", str(out_fail)])
    assert not out_fail.exists()

    out_ok = tmp_path / "unavailable.json"
    rc = cip.main(["--repo", "Harlan144/Agents4Bio", "--out", str(out_ok), "--allow-api-error"])
    assert rc == 0
    doc = json.loads(out_ok.read_text(encoding="utf-8"))
    assert doc["status"] == "unavailable"
    assert doc["in_progress_drafts"] is None
    assert doc["open_prs"] is None
    assert "simulated 503" in doc["error"]

    # Bad pagination host or missing updated_at must fail loudly
    with pytest.raises(cip.GitHubApiError, match="non-GitHub-API"):
        cip.fetch_open_pulls(
            "org/repo",
            fetcher=lambda _u, _h, _t: ([], '<https://evil.example/next>; rel="next"'),
        )
    with pytest.raises(cip.GitHubApiError, match="updated_at"):
        cip.count_in_progress_pulls([{"state": "open", "draft": True}])


def _extract_live_in_progress_tile(live_html: str) -> str:
    hero = live_html.split('<div class="metrics-row live-metrics-row">', 1)[1].split("</div>\n    </section>", 1)[0]
    assert hero.count('class="metric-item"') == 4
    assert '<div class="metric-label">Last built</div>' not in hero
    assert '<div class="metric-label">In progress</div>' in hero
    return hero.split('data-live-in-progress-count>', 1)[1].split("</div>", 1)[0]


@pytest.mark.slow
def test_web_build_renders_in_progress_counts_omitted_and_validation(
    tmp_path: Path, export_fixture: Path
) -> None:
    # Omitted flag preserves existing behavior cleanly (Live tile renders &mdash;)
    out_omitted = tmp_path / "dist_omitted"
    rc0 = web_build.main(["--export-dir", str(export_fixture), "--out-dir", str(out_omitted)])
    assert rc0 == 0
    home_omitted = (out_omitted / "index.html").read_text(encoding="utf-8")
    assert "data-in-progress-note" not in home_omitted
    assert "in progress right now" not in home_omitted
    live_omitted = (out_omitted / "live" / "index.html").read_text(encoding="utf-8")
    assert _extract_live_in_progress_tile(live_omitted) == "&mdash;"

    # N > 1 (plural) -> Live "In progress" tile renders integer only (no timestamp)
    p3 = tmp_path / "ip3.json"
    p3.write_text(
        json.dumps(
            {
                "status": "ok",
                "in_progress_drafts": 3,
                "open_prs": 5,
                "stale_draft_hours": 6.0,
                "checked_at": "2026-12-04T21:55:00Z",
            }
        ),
        encoding="utf-8",
    )
    out3 = tmp_path / "dist_3"
    rc3 = web_build.main(
        ["--export-dir", str(export_fixture), "--in-progress-json", str(p3), "--out-dir", str(out3)]
    )
    assert rc3 == 0
    home3 = (out3 / "index.html").read_text(encoding="utf-8")
    assert "data-in-progress-note" not in home3
    assert "3 papers in progress right now" not in home3
    live3 = (out3 / "live" / "index.html").read_text(encoding="utf-8")
    assert _extract_live_in_progress_tile(live3) == "3"
    assert "21:55 UTC" not in live3

    # N == 1 (singular)
    p1 = tmp_path / "ip1.json"
    p1.write_text(json.dumps({"in_progress_drafts": 1, "checked_at": "2026-12-04T21:55:00Z"}), encoding="utf-8")
    out1 = tmp_path / "dist_1"
    web_build.build_first_slice(export_fixture, out1, repo_root=REPO_ROOT, in_progress_json=p1)
    home1 = (out1 / "index.html").read_text(encoding="utf-8")
    assert "data-in-progress-note" not in home1
    assert "1 paper in progress right now" not in home1
    live1 = (out1 / "live" / "index.html").read_text(encoding="utf-8")
    assert _extract_live_in_progress_tile(live1) == "1"

    # N == 0 -> Home keeps it hidden; Live tile renders "0"
    p0 = tmp_path / "ip0.json"
    p0.write_text(
        json.dumps({"status": "ok", "in_progress_drafts": 0, "open_prs": 0, "checked_at": "2026-12-04T21:55:00Z"}),
        encoding="utf-8",
    )
    out0 = tmp_path / "dist_0"
    web_build.build_first_slice(export_fixture, out0, repo_root=REPO_ROOT, in_progress_json=p0)
    home0 = (out0 / "index.html").read_text(encoding="utf-8")
    assert "data-in-progress-note" not in home0
    assert "0 papers in progress right now" not in home0
    live0 = (out0 / "live" / "index.html").read_text(encoding="utf-8")
    assert _extract_live_in_progress_tile(live0) == "0"

    # status == unavailable -> Live tile renders &mdash;; XSS payload in checked_at never renders
    pu = tmp_path / "ipu.json"
    pu.write_text(
        json.dumps({"status": "unavailable", "in_progress_drafts": None, "checked_at": HOSTILE}),
        encoding="utf-8",
    )
    outu = tmp_path / "dist_u"
    web_build.build_first_slice(export_fixture, outu, repo_root=REPO_ROOT, in_progress_json=pu)
    homeu = (outu / "index.html").read_text(encoding="utf-8")
    assert "data-in-progress-note" not in homeu
    assert "In-progress count unavailable right now" not in homeu
    assert "<script>alert(2)</script>" not in homeu
    liveu = (outu / "live" / "index.html").read_text(encoding="utf-8")
    assert _extract_live_in_progress_tile(liveu) == "&mdash;"
    assert "<script>alert(2)</script>" not in liveu

    p_xss = tmp_path / "ip_xss.json"
    p_xss.write_text(
        json.dumps({"status": "ok", "in_progress_drafts": 2, "open_prs": 2, "checked_at": HOSTILE}),
        encoding="utf-8",
    )
    out_xss = tmp_path / "dist_xss"
    web_build.build_first_slice(export_fixture, out_xss, repo_root=REPO_ROOT, in_progress_json=p_xss)
    home_xss = (out_xss / "index.html").read_text(encoding="utf-8")
    assert "data-in-progress-note" not in home_xss
    assert "2 papers in progress right now" not in home_xss
    assert "<script>alert(2)</script>" not in home_xss
    live_xss = (out_xss / "live" / "index.html").read_text(encoding="utf-8")
    assert _extract_live_in_progress_tile(live_xss) == "2"
    assert "<script>alert(2)</script>" not in live_xss
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" not in live_xss

    # Invalid / missing in-progress JSON fails loudly
    with pytest.raises(FileNotFoundError):
        web_build.build_first_slice(
            export_fixture, tmp_path / "out_missing", repo_root=REPO_ROOT, in_progress_json=tmp_path / "nope.json"
        )
    bad_bool = tmp_path / "bad_bool.json"
    bad_bool.write_text(json.dumps({"in_progress_drafts": True}), encoding="utf-8")
    with pytest.raises(ValueError, match="non-negative integer"):
        web_build.build_first_slice(
            export_fixture, tmp_path / "out_bad_bool", repo_root=REPO_ROOT, in_progress_json=bad_bool
        )
    bad_neg = tmp_path / "bad_neg.json"
    bad_neg.write_text(json.dumps({"in_progress_drafts": -1}), encoding="utf-8")
    with pytest.raises(ValueError, match="non-negative integer"):
        web_build.build_first_slice(
            export_fixture, tmp_path / "out_bad_neg", repo_root=REPO_ROOT, in_progress_json=bad_neg
        )


def test_live_hero_in_progress_validation_and_date_only_footer_across_pages(
    tmp_path: Path, export_fixture: Path
) -> None:
    export = web_build.load_checked_export(export_fixture, REPO_ROOT)
    for bad_val in (True, False, -1, "3", 3.0, None):
        hero_bad = web_build._render_live_hero(export, in_progress={"status": "ok", "in_progress_drafts": bad_val})
        assert _extract_live_in_progress_tile(hero_bad) == "&mdash;"
    hero_unavail = web_build._render_live_hero(export, in_progress={"status": "unavailable", "in_progress_drafts": 7})
    assert _extract_live_in_progress_tile(hero_unavail) == "&mdash;"
    hero_zero = web_build._render_live_hero(export, in_progress={"status": "ok", "in_progress_drafts": 0})
    assert _extract_live_in_progress_tile(hero_zero) == "0"
    hero_42 = web_build._render_live_hero(
        export, in_progress={"status": "ok", "in_progress_drafts": 42, "checked_label": "2026-12-08 21:05 UTC"}
    )
    assert _extract_live_in_progress_tile(hero_42) == "42"
    assert "2026-12-08" not in hero_42

    assert web_build._format_build_date_only("2026-12-08 21:05 UTC") == "2026-12-08"
    assert web_build._format_build_date_only("2026-12-08T21:05:00Z") == "2026-12-08"
    assert web_build._format_build_date_only("2026-12-08T23:30:00-05:00") == "2026-12-09"
    assert web_build._format_build_date_only("2026-12-08") == "2026-12-08"
    assert web_build._format_built_at_iso("2026-12-08 21:05 UTC") == "2026-12-08T21:05:00Z"
    assert web_build._format_built_at_iso("2026-12-08 21:05:09 UTC") == "2026-12-08T21:05:09Z"
    assert web_build._format_built_at_iso("2026-12-08T21:05:00Z") == "2026-12-08T21:05:00Z"
    assert web_build._format_built_at_iso("2026-12-08T23:30:00-05:00") == "2026-12-09T04:30:00Z"
    for bad_stamp in ("", "   ", "not-a-timestamp", "2026-02-30", "2026-12-08T21:05:00", None):
        with pytest.raises(ValueError):
            web_build._format_build_date_only(bad_stamp)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            web_build._format_built_at_iso(bad_stamp)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        web_build._format_built_at_iso("2026-12-08")

    out_dir = tmp_path / "dist_date_only"
    web_build.build_first_slice(
        export_fixture,
        out_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-08 21:05 UTC",
    )

    page_rels = [
        "index.html",
        "points/index.html",
        "papers/index.html",
        "live/index.html",
        "map/index.html",
    ]
    for p in [out_dir / rel for rel in page_rels]:
        txt = p.read_text(encoding="utf-8")
        assert '<meta name="a4b-built-at" content="2026-12-08T21:05:00Z" />' in txt
        assert "Last built 2026-12-08 &middot;" in txt
        assert "21:05 UTC" not in txt
        assert "Last built 2026-12-08 21:05 UTC" not in txt

    home_html = (out_dir / "index.html").read_text(encoding="utf-8")
    explore_sec = home_html.split('<section id="explore"', 1)[1].split("</section>", 1)[0]
    assert "Last updated" not in explore_sec
    assert "2026-12-08" not in explore_sec

    points_html = (out_dir / "points" / "index.html").read_text(encoding="utf-8")
    points_head = points_html.split("<h2>Points per contributor</h2>", 1)[1].split("</div>", 1)[0]
    assert "Last updated" not in points_head
    assert "2026-12-08" not in points_head

    papers_html = (out_dir / "papers" / "index.html").read_text(encoding="utf-8")
    papers_head = papers_html.split("<h2>All papers (", 1)[1].split("</div>", 1)[0]
    assert "Last updated" not in papers_head
    assert "Open Map preview" in papers_head
    download_card = papers_html.split('id="map-download"', 1)[1].split("</section>", 1)[0]
    assert "built <strong>2026-12-08</strong>" in download_card

    live_html = (out_dir / "live" / "index.html").read_text(encoding="utf-8")
    live_recent_head = live_html.split("<h2>Recently entered papers (", 1)[1].split("</div>", 1)[0]
    assert "Updated " not in live_recent_head
    assert "2026-12-08" not in live_recent_head
    assert "Full papers table" in live_recent_head

    contrib_body = web_build._render_contributor_body(
        "fake_alice",
        1,
        1,
        11,
        [],
        "2026-12-08 21:05 UTC",
    )
    contrib_head = contrib_body.split("<h2>Submitted papers (", 1)[1].split("</div>", 1)[0]
    assert "Updated " not in contrib_head
    assert "2026-12-08" not in contrib_head
    assert "21:05 UTC" not in contrib_head
    assert "Unverified entries for fake_alice" in contrib_head


def test_pages_workflow_runs_every_15_minutes_and_wires_in_progress_json() -> None:
    pages_raw = (REPO_ROOT / ".github" / "workflows" / "pages.yml").read_text(encoding="utf-8")
    pages_doc = yaml.safe_load(pages_raw)
    triggers = pages_doc.get("on") or pages_doc.get(True)

    assert triggers["schedule"] == [{"cron": "*/15 * * * *"}]
    assert pages_doc["concurrency"] == {"group": "pages", "cancel-in-progress": False}
    assert "scripts/count_in_progress_prs.py" in pages_raw
    assert "--allow-api-error" in pages_raw
    assert "--in-progress-json _site_work/in_progress.json" in pages_raw
    assert '--site-url "https://agents4bio.com"' in pages_raw
    assert pages_doc["jobs"]["build"]["if"] == "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'"
    assert pages_doc["jobs"]["deploy"]["if"] == "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'"
