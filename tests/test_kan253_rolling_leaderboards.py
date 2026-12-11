"""KAN-253 Part A: Rolling 7-day and 30-day leaderboards alongside All-Time."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402
import web.gamification as web_gami  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"


pytestmark = pytest.mark.usefixtures("no_network")

from conftest import write_paper_entry


def _write_v02_entry(papers_root: Path, paper_id: str, contributor: str, n_claims: int) -> Path:
    return write_paper_entry(
        papers_root, paper_id, n_claims=n_claims, contributor=contributor,
        agent="claude-code", model="claude-sonnet-4-5",
        title=f"FAKE rolling study {paper_id}", disease_label="lymphangioleiomyomatosis",
    )


def _git_commit(repo_dir: Path, when: datetime, msg: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test-runner",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test-runner",
        "GIT_AUTHOR_DATE": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "GIT_COMMITTER_DATE": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True, env=env)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", msg], check=True, env=env, capture_output=True)


def _panel_html(page_html: str, tab_key: str) -> str:
    m = re.search(rf'<div class="lb-panel" role="tabpanel" data-lb-panel="{re.escape(tab_key)}"[^>]*>(.*?)</div>\s*(?=<div class="lb-panel"|</section>)', page_html, re.S)
    assert m, f"missing leaderboard panel {tab_key}"
    return m.group(1)


def test_rolling_7d_and_30d_leaderboards_respect_windows_and_exclude_maintainers(
    tmp_path: Path, views_dir: Path, synth_reg: Registry,
) -> None:
    repo = tmp_path / "repo"
    papers_root = repo / "papers"
    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "dist"

    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)

    ref_dt = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)
    built_at = ref_dt.strftime("%Y-%m-%d %H:%M UTC")

    old_entry = _write_v02_entry(papers_root, "PMC0000901", "old_carol", 20)
    _git_commit(repo, ref_dt - timedelta(days=45), "Add old_carol paper")

    mid_entry = _write_v02_entry(papers_root, "PMC0000902", "mid_bob", 5)
    _git_commit(repo, ref_dt - timedelta(days=15), "Add mid_bob paper")

    recent_entry = _write_v02_entry(papers_root, "PMC0000903", "recent_alice", 2)
    _git_commit(repo, ref_dt - timedelta(days=2), "Add recent_alice paper")

    maint_entry = _write_v02_entry(papers_root, "PMC0000904", "Harlan144", 30)
    _git_commit(repo, ref_dt - timedelta(days=1), "Add maintainer paper")

    # Adding another non-paper file inside old_carol's folder later must not promote old_carol into 7d.
    (old_entry / "notes_marker.txt").write_text("touch\n", encoding="utf-8")
    _git_commit(repo, ref_dt - timedelta(hours=6), "Touch old folder")

    for entry_dir in (old_entry, mid_entry, recent_entry, maint_entry):
        assert validate_entry(entry_dir, reg=synth_reg) == []

    export_site_data([DISEASE], papers_root, views_dir, exp_dir, include_share_alike=False, reg=synth_reg)
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at=built_at,
        site_url="https://agents4bio.com",
        papers_root=papers_root,
    )

    # Home stays plain All-Time top 5 with NO 7d/30d window tabs (owner ruling)
    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    assert 'data-lb-tab="all"' not in home_html
    assert 'data-lb-tab="30d"' not in home_html
    assert 'data-lb-tab="7d"' not in home_html
    assert "7-day and 30-day windows count merged paper entries" not in home_html

    html_txt = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    assert 'role="tablist"' in html_txt
    assert 'data-lb-tab="all"' in html_txt
    assert 'data-lb-tab="30d"' in html_txt
    assert 'data-lb-tab="7d"' in html_txt

    all_panel = _panel_html(html_txt, "all")
    p30_panel = _panel_html(html_txt, "30d")
    p7_panel = _panel_html(html_txt, "7d")

    for panel in (all_panel, p30_panel, p7_panel):
        assert "Harlan144" not in panel

    assert "old_carol" in all_panel and "mid_bob" in all_panel and "recent_alice" in all_panel
    assert "old_carol" not in p30_panel and "mid_bob" in p30_panel and "recent_alice" in p30_panel
    assert "old_carol" not in p7_panel and "mid_bob" not in p7_panel and "recent_alice" in p7_panel
    assert "7-day and 30-day windows count merged paper entries by git commit date" in p7_panel

    # Building the same export with a later built_at must anchor windows at built_at, not at the last commit.
    site_dir_later = tmp_path / "dist_later"
    later_built_at = (ref_dt + timedelta(days=10)).strftime("%Y-%m-%d %H:%M UTC")
    web_build.build_first_slice(
        exp_dir,
        site_dir_later,
        repo_root=REPO_ROOT,
        built_at=later_built_at,
        site_url="https://agents4bio.com",
        papers_root=papers_root,
    )
    later_points = (site_dir_later / "points" / "index.html").read_text(encoding="utf-8")
    later_7d = _panel_html(later_points, "7d")
    later_30d = _panel_html(later_points, "30d")
    assert "recent_alice" not in later_7d
    assert "recent_alice" in later_30d


def test_rolling_windows_degrade_cleanly_without_git_history(
    tmp_path: Path, views_dir: Path, synth_reg: Registry,
) -> None:
    papers_root = tmp_path / "plain_papers"
    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "dist"

    entry = _write_v02_entry(papers_root, "PMC0000911", "plain_alice", 3)
    assert validate_entry(entry, reg=synth_reg) == []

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
    all_panel = _panel_html(points_html, "all")
    p7_panel = _panel_html(points_html, "7d")
    assert "plain_alice" in all_panel
    assert "Rolling 7-day and 30-day windows require git commit history" in p7_panel


def test_rolling_window_boundaries_points_sorting_and_date_rules(tmp_path: Path) -> None:
    ref_ts = 1_800_000_000
    day = 86400
    contributors_doc = {
        "contributors": [
            {
                "contributor": "high_bob",
                "entries": [{"entry_rel": "papers/PMC10/PMC1001", "claims": 4, "points": 14}],
            },
            {
                "contributor": "low_alice",
                "entries": [{"entry_rel": "papers/PMC10/PMC1002", "claims": 1, "points": 11}],
            },
            {
                "contributor": "edge_carol",
                "entries": [{"entry_rel": "papers/PMC10/PMC1003", "claims": 9, "points": 19}],
            },
            {
                "contributor": "past_dave",
                "entries": [{"entry_rel": "papers/PMC10/PMC1004", "claims": 5, "points": 15}],
            },
            {
                "contributor": "future_eve",
                "entries": [{"entry_rel": "papers/PMC10/PMC1005", "claims": 8, "points": 18}],
            },
        ]
    }
    stamps = {
        "papers/PMC10/PMC1001": ref_ts - 2 * day,
        "papers/PMC10/PMC1002": ref_ts - 3 * day,
        "papers/PMC10/PMC1003": ref_ts - 7 * day,
        "papers/PMC10/PMC1004": ref_ts - 7 * day - 1,
        "papers/PMC10/PMC1005": ref_ts + 60,
    }
    rows_7d = web_gami.compute_rolling_leaderboard_rows(
        contributors_doc,
        stamps,
        reference_ts=ref_ts,
        window_days=7,
    )
    assert [(r["contributor"], r["points"], r["claims"]) for r in rows_7d] == [
        ("edge_carol", 19, 9),
        ("high_bob", 14, 4),
        ("low_alice", 11, 1),
    ]
    assert web_gami.parse_built_at_epoch("2026-12-07 15:00 UTC") == int(datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc).timestamp())
    assert web_gami.parse_built_at_epoch("2026-12-07 15:00:05 UTC") == int(datetime(2026, 12, 7, 15, 0, 5, tzinfo=timezone.utc).timestamp())
    assert web_gami.parse_built_at_epoch("2026-12-07T15:00:00Z") == int(datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc).timestamp())
    assert web_gami.parse_built_at_epoch("not-a-timestamp", fallback_ts=42) == 42


def test_git_timestamps_use_committer_date_earliest_add_shallow_check_and_pinned_renames(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)

    ref_dt = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)
    old_committer = ref_dt - timedelta(days=45)
    recent_author = ref_dt - timedelta(days=1)

    p1 = papers / "PMC10" / "PMC1000010"
    p1.mkdir(parents=True)
    (p1 / "paper.yaml").write_text("paper_id: PMC1000010\n", encoding="utf-8")
    env_split = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test-runner",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test-runner",
        "GIT_AUTHOR_DATE": recent_author.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "GIT_COMMITTER_DATE": old_committer.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env_split)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "Add PMC1000010"], check=True, env=env_split, capture_output=True)

    # Modify paper.yaml, delete + re-add paper.yaml, and move another entry under two rename configs.
    (p1 / "paper.yaml").write_text("paper_id: PMC1000010\n# edited\n", encoding="utf-8")
    _git_commit(repo, recent_author, "Edit paper.yaml")
    (p1 / "paper.yaml").unlink()
    _git_commit(repo, recent_author, "Delete paper.yaml")
    (p1 / "paper.yaml").write_text("paper_id: PMC1000010\n", encoding="utf-8")
    _git_commit(repo, recent_author, "Re-add paper.yaml")

    p2 = papers / "PMC20" / "PMC2000020"
    p2.mkdir(parents=True)
    (p2 / "paper.yaml").write_text("paper_id: PMC2000020\n", encoding="utf-8")
    _git_commit(repo, old_committer, "Add PMC2000020")
    p2_moved = papers / "PMC20_moved" / "PMC2000020"
    p2_moved.parent.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "mv", str(p2), str(p2_moved)], check=True)
    _git_commit(repo, recent_author, "Move PMC2000020")

    # Committing a non-paper file first must not backdate a folder whose paper.yaml is committed later.
    p3 = papers / "PMC30" / "PMC3000030"
    p3.mkdir(parents=True)
    (p3 / "notes.txt").write_text("draft notes\n", encoding="utf-8")
    _git_commit(repo, old_committer, "Add notes before paper.yaml in PMC3000030")
    (p3 / "paper.yaml").write_text("paper_id: PMC3000030\n", encoding="utf-8")
    _git_commit(repo, recent_author, "Add PMC3000030 paper.yaml later")

    ts, ok = web_gami.collect_paper_first_commit_timestamps(papers)
    assert ok is True
    assert ts["papers/PMC10/PMC1000010"] == int(old_committer.timestamp())
    assert "papers/PMC20_moved/PMC2000020" not in ts
    assert ts["papers/PMC30/PMC3000030"] == int(recent_author.timestamp())

    # Pinned -M gives identical results regardless of global diff.renames setting.
    old_cfg = os.environ.get("GIT_CONFIG_GLOBAL")
    try:
        results = []
        for val in ("true", "false"):
            cfg = tmp_path / f"gitconfig_{val}"
            cfg.write_text(f"[diff]\n\trenames = {val}\n", encoding="utf-8")
            os.environ["GIT_CONFIG_GLOBAL"] = str(cfg)
            results.append(web_gami.collect_paper_first_commit_timestamps(papers))
        assert results[0] == results[1]
    finally:
        if old_cfg is None:
            os.environ.pop("GIT_CONFIG_GLOBAL", None)
        else:
            os.environ["GIT_CONFIG_GLOBAL"] = old_cfg

    # Shallow clones must be flagged git_available=False so windows do not misreport partial history.
    shallow = tmp_path / "shallow"
    subprocess.run(["git", "clone", "--depth", "1", f"file://{repo}", str(shallow)], check=True, capture_output=True)
    shallow_ts, shallow_ok = web_gami.collect_paper_first_commit_timestamps(shallow / "papers")
    assert shallow_ok is False
    assert shallow_ts == {}
