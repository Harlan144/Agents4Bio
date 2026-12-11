"""KAN-208: daily site health check script, issue deduplication, and workflow security invariants."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "check_site_health.py"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "health_check.yml"
PAGES_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "pages.yml"

sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import check_site_health as csh  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, stage_synth_kan129_papers  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"

SAMPLE_JOIN_TXT = "# Join Agents for Biology\n\nRun `a4b check-paper papers/<shard>/PMC<id>`.\n"
SAMPLE_ROBOTS_TXT = "User-agent: *\nAllow: /\n\nSitemap: https://agents4bio.com/sitemap.xml\n"


pytestmark = pytest.mark.usefixtures("no_network")

def _render_sample_index(
    *,
    stamp: str | None = "2026-12-04T12:00:00Z",
    footer_date: str | None = None,
    links: tuple[str, ...] = (
        "index.html",
        "map/index.html",
        "desk/index.html",
        "walkthrough/index.html",
        "points/index.html",
        "join/index.html",
        "join.txt",
    ),
    title: str = "Home | Agents for Biology",
) -> str:
    nav = "\n".join(f'<a href="{href}">{href}</a>' for href in links if href != "join.txt")
    footer_join = '<a href="join.txt">join.txt</a>' if "join.txt" in links else ""
    meta_tag = f'<meta name="a4b-built-at" content="{stamp}" />' if stamp is not None else ""
    visible_date = footer_date if footer_date is not None else (stamp[:10] if stamp is not None else None)
    built_span = f"Last built {visible_date} &middot; " if visible_date is not None else ""
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        f"<head>{meta_tag}<title>{title}</title></head>\n"
        "<body>\n"
        f"<header><span>Agents for Biology</span><nav>{nav}</nav></header>\n"
        "<main><h1>An open map of biology, built by agents.</h1></main>\n"
        f"<footer><span>{built_span}{footer_join}</span></footer>\n"
        "</body>\n"
        "</html>\n"
    )


def _make_fetcher(responses: dict[str, tuple[int, str] | Exception]) -> csh.UrlFetcher:
    def _fetch(url: str, timeout: float) -> tuple[int, str]:
        assert timeout > 0
        val = responses[url]
        if isinstance(val, Exception):
            raise val
        return val

    return _fetch


def test_healthy_live_site_and_built_index_match(tmp_path: Path) -> None:
    now = datetime(2026, 12, 4, 23, 0, tzinfo=timezone.utc)
    live_html = _render_sample_index(stamp="2026-12-04T22:30:00Z")
    built_index = tmp_path / "_site_dist" / "index.html"
    built_index.parent.mkdir(parents=True)
    built_index.write_text(_render_sample_index(stamp="2026-12-04T23:00:00Z"), encoding="utf-8")

    fetcher = _make_fetcher(
        {
            "https://agents4bio.com/": (200, live_html),
            "https://agents4bio.com/join.txt": (200, SAMPLE_JOIN_TXT),
            "https://agents4bio.com/robots.txt": (200, SAMPLE_ROBOTS_TXT),
        }
    )

    report = csh.check_site_health(
        site_url="https://agents4bio.com/",
        max_age_hours=36.0,
        built_index=built_index,
        now=now,
        fetcher=fetcher,
    )
    assert report["status"] == "ok"
    assert report["errors"] == []
    assert report["live_built_at"] == "2026-12-04T22:30:00Z"
    assert report["live_built_at_iso"] == "2026-12-04T22:30:00Z"
    assert report["age_hours"] == 0.5
    assert report["built_index"]["ok"] is True
    assert report["built_index"]["built_at"] == "2026-12-04T23:00:00Z"
    assert report["built_index"]["missing_links"] == []
    assert all(ep["ok"] for ep in report["endpoints"].values())


def test_stale_build_stamp_over_36h_fails_and_boundary_passes() -> None:
    now = datetime(2026, 12, 4, 20, 0, tzinfo=timezone.utc)
    base_responses = {
        "https://agents4bio.com/join.txt": (200, SAMPLE_JOIN_TXT),
        "https://agents4bio.com/robots.txt": (200, SAMPLE_ROBOTS_TXT),
    }

    exact_36h = csh.check_site_health(
        max_age_hours=36.0,
        now=now,
        fetcher=_make_fetcher(
            {
                **base_responses,
                "https://agents4bio.com/": (200, _render_sample_index(stamp="2026-12-03T08:00:00Z")),
            }
        ),
    )
    assert exact_36h["status"] == "ok"
    assert exact_36h["age_hours"] == 36.0

    stale = csh.check_site_health(
        max_age_hours=36.0,
        now=now,
        fetcher=_make_fetcher(
            {
                **base_responses,
                "https://agents4bio.com/": (200, _render_sample_index(stamp="2026-12-03T07:59:00Z")),
            }
        ),
    )
    assert stale["status"] == "unhealthy"
    assert stale["age_hours"] > 36.0
    assert any("stale" in err for err in stale["errors"])


def test_missing_stamp_and_http_500_fail_loudly(tmp_path: Path) -> None:
    now = datetime(2026, 12, 4, 20, 0, tzinfo=timezone.utc)

    missing_stamp = csh.check_site_health(
        now=now,
        fetcher=_make_fetcher(
            {
                "https://agents4bio.com/": (200, _render_sample_index(stamp=None, footer_date="2026-12-04")),
                "https://agents4bio.com/join.txt": (200, SAMPLE_JOIN_TXT),
                "https://agents4bio.com/robots.txt": (200, SAMPLE_ROBOTS_TXT),
            }
        ),
    )
    assert missing_stamp["status"] == "unhealthy"
    assert missing_stamp["endpoints"]["https://agents4bio.com/"]["ok"] is False
    assert any("a4b-built-at" in err for err in missing_stamp["errors"])

    http_500 = csh.check_site_health(
        now=now,
        fetcher=_make_fetcher(
            {
                "https://agents4bio.com/": (500, "Internal Server Error"),
                "https://agents4bio.com/join.txt": (200, "<html>not join text</html>"),
                "https://agents4bio.com/robots.txt": csh.SiteFetchError("timed out"),
            }
        ),
    )
    assert http_500["status"] == "unhealthy"
    assert http_500["endpoints"]["https://agents4bio.com/"]["status"] == 500
    assert http_500["endpoints"]["https://agents4bio.com/join.txt"]["ok"] is False
    assert http_500["endpoints"]["https://agents4bio.com/robots.txt"]["ok"] is False
    assert len(http_500["errors"]) == 3

    # Missing key page link compared against local built _site_dist/index.html
    built_index = tmp_path / "index.html"
    built_index.write_text(_render_sample_index(stamp="2026-12-04T19:50:00Z"), encoding="utf-8")
    missing_link_html = _render_sample_index(
        stamp="2026-12-04T19:45:00Z",
        links=("index.html", "map/index.html", "join.txt"),
    )
    broken_nav = csh.check_site_health(
        built_index=built_index,
        now=now,
        fetcher=_make_fetcher(
            {
                "https://agents4bio.com/": (200, missing_link_html),
                "https://agents4bio.com/join.txt": (200, SAMPLE_JOIN_TXT),
                "https://agents4bio.com/robots.txt": (200, SAMPLE_ROBOTS_TXT),
            }
        ),
    )
    assert broken_nav["status"] == "unhealthy"
    assert broken_nav["built_index"]["ok"] is False
    assert "points/index.html" in broken_nav["built_index"]["missing_links"]
    assert any("missing key page links" in err for err in broken_nav["errors"])


def test_extract_last_built_meta_strict_parsing_and_no_footer_fallback() -> None:
    # Accepts both attribute orders and optional self-closing slash.
    html_rev = '<html><head><meta content="2026-12-08T21:05:00Z" name="a4b-built-at"></head></html>'
    stamp, dt = csh.extract_last_built(html_rev)
    assert stamp == "2026-12-08T21:05:00Z"
    assert dt == datetime(2026, 12, 8, 21, 5, 0, tzinfo=timezone.utc)

    html_self_closing = '<html><head><meta name="a4b-built-at" content="2026-12-08T21:05:30Z" /></head></html>'
    stamp2, dt2 = csh.extract_last_built(html_self_closing)
    assert stamp2 == "2026-12-08T21:05:30Z"
    assert dt2 == datetime(2026, 12, 8, 21, 5, 30, tzinfo=timezone.utc)

    # Absent meta tag MUST fail loudly even when date-only or legacy UTC footer text is present.
    date_only_footer = _render_sample_index(stamp=None, footer_date="2026-12-08")
    assert "Last built 2026-12-08" in date_only_footer
    with pytest.raises(ValueError, match="a4b-built-at"):
        csh.extract_last_built(date_only_footer)

    legacy_footer = (
        "<!DOCTYPE html><html><head><title>Home</title></head>"
        "<body><footer><span>Last built 2026-12-08 21:05 UTC &middot;</span></footer></body></html>"
    )
    with pytest.raises(ValueError, match="a4b-built-at"):
        csh.extract_last_built(legacy_footer)

    # Commented-out meta tag must be ignored.
    commented_only = '<html><head><!-- <meta name="a4b-built-at" content="2026-12-08T21:05:00Z" /> --></head></html>'
    with pytest.raises(ValueError, match="a4b-built-at"):
        csh.extract_last_built(commented_only)

    # Malformed / date-only / non-UTC / impossible calendar dates / duplicates fail loudly.
    for bad_content in (
        "",
        "2026-12-08",
        "2026-12-08 21:05 UTC",
        "2026-12-08T21:05:00",
        "2026-12-08T21:05:00+00:00",
        "2026-02-30T21:05:00Z",
        "not-a-timestamp",
    ):
        bad_html = f'<html><head><meta name="a4b-built-at" content="{bad_content}" /></head></html>'
        with pytest.raises(ValueError):
            csh.extract_last_built(bad_html)

    dup_html = (
        '<html><head>'
        '<meta name="a4b-built-at" content="2026-12-08T21:05:00Z" />'
        '<meta name="a4b-built-at" content="2026-12-08T22:05:00Z" />'
        "</head></html>"
    )
    with pytest.raises(ValueError, match="multiple"):
        csh.extract_last_built(dup_html)


def test_health_check_end_to_end_on_web_build_index(
    tmp_path: Path, views_dir_open_core: Path, synth_reg: Registry,
) -> None:
    papers_root = tmp_path / "papers"
    exp_dir = tmp_path / "export"
    out_dir = tmp_path / "site_dist"

    stage_synth_kan129_papers(tmp_path, licence="CC-BY-4.0")
    export_site_data([SYNTH_DISEASE], papers_root, views_dir_open_core, exp_dir, include_share_alike=False, reg=synth_reg)

    web_build.build_first_slice(
        exp_dir,
        out_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-08 21:05 UTC",
    )

    built_index = out_dir / "index.html"
    index_html = built_index.read_text(encoding="utf-8")
    assert '<meta name="a4b-built-at" content="2026-12-08T21:05:00Z" />' in index_html
    assert "Last built 2026-12-08 &middot;" in index_html
    assert "21:05 UTC" not in index_html

    stamp, built_dt = csh.extract_last_built(index_html)
    assert stamp == "2026-12-08T21:05:00Z"
    assert built_dt == datetime(2026, 12, 8, 21, 5, 0, tzinfo=timezone.utc)

    now = datetime(2026, 12, 9, 9, 5, 0, tzinfo=timezone.utc)
    report = csh.check_site_health(
        site_url="https://agents4bio.com",
        max_age_hours=36.0,
        built_index=built_index,
        now=now,
        fetcher=_make_fetcher(
            {
                "https://agents4bio.com/": (200, index_html),
                "https://agents4bio.com/join.txt": (200, (out_dir / "join.txt").read_text(encoding="utf-8")),
                "https://agents4bio.com/robots.txt": (200, (out_dir / "robots.txt").read_text(encoding="utf-8")),
            }
        ),
    )
    assert report["status"] == "ok"
    assert report["errors"] == []
    assert report["live_built_at"] == "2026-12-08T21:05:00Z"
    assert report["live_built_at_iso"] == "2026-12-08T21:05:00Z"
    assert report["age_hours"] == 12.0
    assert report["built_index"]["ok"] is True
    assert report["built_index"]["built_at"] == "2026-12-08T21:05:00Z"

    # Also verify --built-index path fails loudly when built_index lacks the meta tag.
    bad_built = tmp_path / "bad_index.html"
    bad_built.write_text(
        index_html.replace('<meta name="a4b-built-at" content="2026-12-08T21:05:00Z" />', ""),
        encoding="utf-8",
    )
    bad_report = csh.check_site_health(
        site_url="https://agents4bio.com",
        max_age_hours=36.0,
        built_index=bad_built,
        now=now,
        fetcher=_make_fetcher(
            {
                "https://agents4bio.com/": (200, index_html),
                "https://agents4bio.com/join.txt": (200, (out_dir / "join.txt").read_text(encoding="utf-8")),
                "https://agents4bio.com/robots.txt": (200, (out_dir / "robots.txt").read_text(encoding="utf-8")),
            }
        ),
    )
    assert bad_report["status"] == "unhealthy"
    assert bad_report["built_index"]["ok"] is False
    assert any("a4b-built-at" in err for err in bad_report["errors"])


def test_cli_outputs_json_report_and_exit_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_ok = tmp_path / "ok.json"
    monkeypatch.setattr(
        csh,
        "_default_fetch_url",
        _make_fetcher(
            {
                "https://agents4bio.com/": (200, _render_sample_index(stamp="2099-01-01T00:00:00Z")),
                "https://agents4bio.com/join.txt": (200, SAMPLE_JOIN_TXT),
                "https://agents4bio.com/robots.txt": (200, SAMPLE_ROBOTS_TXT),
            }
        ),
    )
    assert csh.main(["--out", str(out_ok)]) == 0
    assert json.loads(out_ok.read_text(encoding="utf-8"))["status"] == "ok"

    out_bad = tmp_path / "bad.json"
    monkeypatch.setattr(
        csh,
        "_default_fetch_url",
        _make_fetcher(
            {
                "https://agents4bio.com/": (503, "unavailable"),
                "https://agents4bio.com/join.txt": (200, SAMPLE_JOIN_TXT),
                "https://agents4bio.com/robots.txt": (200, SAMPLE_ROBOTS_TXT),
            }
        ),
    )
    assert csh.main(["--out", str(out_bad)]) == 1
    bad_doc = json.loads(out_bad.read_text(encoding="utf-8"))
    assert bad_doc["status"] == "unhealthy"
    assert any("HTTP 503" in err for err in bad_doc["errors"])


def test_issue_creation_when_no_open_issue_exists() -> None:
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(
        method: str,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any] | None,
        timeout: float,
    ) -> tuple[int, Any, str | None]:
        assert headers["Authorization"] == "Bearer tok-test"
        assert timeout > 0
        calls.append((method, url, payload))
        if method == "GET":
            # Pull requests returned by /issues must be ignored.
            return (200, [{"number": 99, "state": "open", "pull_request": {"url": "..."}}], None)
        assert method == "POST" and url.endswith("/repos/Harlan144/Agents4Bio/issues")
        return (201, {"number": 105, "html_url": "https://github.com/Harlan144/Agents4Bio/issues/105"}, None)

    report = {
        "site_url": "https://agents4bio.com",
        "checked_at": "2026-12-04T23:00:00Z",
        "errors": ["https://agents4bio.com/ returned HTTP 500 (expected 200)"],
        "endpoints": {"https://agents4bio.com/": {"status": 500, "ok": False, "error": "HTTP 500"}},
    }
    res = csh.open_or_update_health_issue(
        "Harlan144/Agents4Bio",
        token="tok-test",
        report=report,
        sha="159f155",
        run_url="https://github.com/Harlan144/Agents4Bio/actions/runs/123",
        request_fn=fake_request,
    )
    assert res == {
        "action": "created",
        "issue_number": 105,
        "html_url": "https://github.com/Harlan144/Agents4Bio/issues/105",
    }
    assert len(calls) == 2
    post_payload = calls[1][2]
    assert post_payload is not None
    assert post_payload["labels"] == ["site-health"]
    assert "@Harlan144" in post_payload["body"]
    assert "HTTP 500" in post_payload["body"]
    assert "159f155" in post_payload["body"]


def test_issue_deduplication_comments_on_existing_open_issue() -> None:
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(
        method: str,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any] | None,
        timeout: float,
    ) -> tuple[int, Any, str | None]:
        calls.append((method, url, payload))
        if method == "GET" and url.endswith("&page=1"):
            return (
                200,
                [{"number": 10, "state": "open", "pull_request": {}}],
                '<https://api.github.com/repos/Harlan144/Agents4Bio/issues?state=open&labels=site-health&per_page=100&page=2>; rel="next"',
            )
        if method == "GET" and url.endswith("&page=2"):
            return (
                200,
                [
                    {
                        "number": 42,
                        "state": "open",
                        "html_url": "https://github.com/Harlan144/Agents4Bio/issues/42",
                    }
                ],
                None,
            )
        assert method == "POST"
        assert url == "https://api.github.com/repos/Harlan144/Agents4Bio/issues/42/comments"
        return (
            201,
            {"html_url": "https://github.com/Harlan144/Agents4Bio/issues/42#issuecomment-1"},
            None,
        )

    res = csh.open_or_update_health_issue(
        "Harlan144/Agents4Bio",
        token="tok-test",
        report=None,
        sha="abc1234",
        run_url="https://github.com/Harlan144/Agents4Bio/actions/runs/456",
        request_fn=fake_request,
    )
    assert res == {
        "action": "commented",
        "issue_number": 42,
        "html_url": "https://github.com/Harlan144/Agents4Bio/issues/42#issuecomment-1",
    }
    assert all(not (m == "POST" and u.endswith("/issues")) for m, u, _ in calls)
    comment_body = calls[-1][2]["body"]
    assert "@Harlan144" in comment_body
    assert "abc1234" in comment_body
    assert "before producing a health JSON report" in comment_body


def test_stdlib_only_isolated_invocation() -> None:
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--help"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    assert "--max-age-hours" in proc.stdout
    assert "--built-index" in proc.stdout
    assert "--report-failure" in proc.stdout


def test_health_check_workflow_security_invariants() -> None:
    raw = WORKFLOW.read_text(encoding="utf-8")
    wf = yaml.safe_load(raw)
    pages_wf = yaml.safe_load(PAGES_WORKFLOW.read_text(encoding="utf-8"))

    assert "pull_request" not in raw
    assert "pull_request_target" not in raw

    triggers = wf.get("on") or wf.get(True)
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert triggers["schedule"] == [{"cron": "37 12 * * *"}]

    assert wf["permissions"] == {}
    assert set(wf["jobs"]) == {"health-check"}

    job = wf["jobs"]["health-check"]
    assert job["if"] == "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'"
    assert job["permissions"] == {"contents": "read", "issues": "write"}

    sha_pin_re = re.compile(r"^actions/[A-Za-z0-9/_-]+@[0-9a-f]{40}$")
    pages_shas = {
        s["uses"].split("@", 1)[0]: s["uses"]
        for j in pages_wf["jobs"].values()
        for s in j["steps"]
        if "uses" in s
    }

    for step in job["steps"]:
        if "uses" in step:
            uses = step["uses"]
            assert sha_pin_re.fullmatch(uses), f"unpinned action {uses!r}"
            action_name = uses.split("@", 1)[0]
            if action_name in pages_shas:
                assert uses == pages_shas[action_name]
            if action_name == "actions/checkout":
                step_with = step.get("with") or {}
                assert "ref" not in step_with
                assert step_with.get("persist-credentials") is False
            if action_name.startswith("actions/cache"):
                assert action_name == "actions/cache/restore"
        if "run" in step:
            assert "${{" not in step["run"], "raw GitHub expression inside run block"

    full_run = "\n".join(s.get("run", "") for s in job["steps"])
    assert "python -I web/build.py" in full_run
    assert "python -I scripts/check_site_health.py" in full_run
    assert "--report-failure" in full_run
    report_step = next(s for s in job["steps"] if "--report-failure" in s.get("run", ""))
    assert report_step.get("if") == "failure()"
