"""KAN-250: Finite completable Missions / Quests with Completed-by walls, site UI, CLI filters, and issue template."""

from __future__ import annotations

import copy
import hashlib
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

from jsonschema import Draft202012Validator
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from a4b import cli, desk_client, paper_search, quests  # noqa: E402
from a4b.claims_hash import claims_content_sha256  # noqa: E402
from a4b.quests import (  # noqa: E402
    QuestError,
    derive_quest_completions_from_git,
    freeze_completed_quests,
    get_quest,
    load_quest_completions,
    load_quests,
    summarize_quests,
    verify_quest_immutability,
    verify_quest_immutability_against_git_ref,
)
from a4b.registry import Registry  # noqa: E402
from a4b.reviews import planted_check, review_task  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
from conftest import write_paper_entry, write_review_file  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE  # noqa: E402
import web.build as web_build  # noqa: E402

SITE_SCHEMA = REPO_ROOT / "src" / "a4b" / "site_export.schema.json"
QUESTS_YAML = REPO_ROOT / "src" / "a4b" / "quests.yaml"
QUEST_COMPLETIONS_YAML = REPO_ROOT / "src" / "a4b" / "quest_completions.yaml"
ISSUE_TEMPLATE = REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "propose-quest.yml"
DISEASE = SYNTH_DISEASE

pytestmark = pytest.mark.usefixtures("no_network")


def _write_quest_manifest(path: Path, doc: Any) -> Path:
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def _valid_quest(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "slug": "alpha-mission",
        "title": "Alpha Pathway Mission",
        "summary": "Curate two synthetic papers on alpha pathway signaling.",
        "status": "active",
        "proposer": "fake-proposer",
        "pmcids": ["PMC9000001", "PMC9000002"],
    }
    base.update(overrides)
    return base


def _epmc_rec(pmcid: str, title: str = "FAKE study title") -> dict[str, Any]:
    return {
        "id": pmcid,
        "source": "PMC",
        "pmcid": pmcid,
        "pmid": "99990001",
        "doi": f"10.1234/fake.{pmcid.lower()}",
        "title": title,
        "pubYear": "2026",
        "journalInfo": {"journal": {"title": "FAKE Journal"}},
        "license": "cc by",
        "isOpenAccess": "Y",
        "inEPMC": "Y",
        "hasSuppl": "N",
        "hasData": "N",
        "hasTMAccessionNumbers": "N",
        "pubTypeList": {"pubType": ["research-article"]},
        "abstractText": "SECRET ABSTRACT THAT MUST NOT LEAK",
    }


def _write_v04_entry(
    papers_root: Path,
    paper_id: str,
    *,
    contributor: str = "fake_alice",
    title: str = "FAKE study",
    n_claims: int = 1,
) -> Path:
    return write_paper_entry(
        papers_root,
        paper_id,
        schema_version="0.4",
        contributor=contributor,
        title=title,
        n_claims=n_claims,
        disease_id=DISEASE,
        disease_label="synthetic fixture condition A",
    )


def _write_valid_review(folder: Path, reviewer: str, reviewer_id: int) -> Path:
    claims_raw = (folder / "claims.yaml").read_bytes()
    claims = yaml.safe_load(claims_raw)["claims"]
    plant = planted_check(folder.name, reviewer_id, claims)
    items = []
    for claim in review_task(folder.name, reviewer_id, claims):
        verdict = "conflicts" if (plant is not None and claim["claim_id"] == plant["claim_id"]) else "agrees"
        item: dict[str, Any] = {
            "claim_id": claim["claim_id"],
            "verdict": verdict,
            "quote": "A sentence from the paper.",
            "where": "Results",
        }
        if verdict == "conflicts":
            item["note"] = "The paper states the opposite."
        items.append(item)
    doc = {
        "schema_version": "review-0.1",
        "paper_id": folder.name,
        "claims_sha256": hashlib.sha256(claims_raw).hexdigest(),
        "claims_content_sha256": claims_content_sha256(claims_raw),
        "provenance": {
            "reviewer": reviewer,
            "reviewer_id": reviewer_id,
            "model": "test-model",
            "reviewed_at": "2026-12-10",
        },
        "verdicts": items,
    }
    return write_review_file(folder, doc)


def test_real_quests_manifest_validates_and_has_known_quests() -> None:
    loaded = load_quests(QUESTS_YAML)
    assert len(loaded) >= 2
    slugs = {q["slug"] for q in loaded}
    assert "mtor-nutrient-sensing" in slugs
    assert "tsc-complex-foundations" in slugs
    ledger = load_quest_completions(QUEST_COMPLETIONS_YAML)
    assert isinstance(ledger, dict)


@pytest.mark.parametrize(
    "bad_doc, match",
    [
        ({"wrong": []}, "must hold one key"),
        ({"quests": []}, "non-empty list"),
        ({"quests": [_valid_quest(slug="BadUpper")]}, "slug"),
        ({"quests": [_valid_quest(slug="bad/slug")]}, "slug"),
        ({"quests": [_valid_quest(), _valid_quest()]}, "duplicate quest slug"),
        ({"quests": [_valid_quest(slug="one"), _valid_quest(slug="ONE")]}, "slug"),
        ({"quests": [_valid_quest(pmcids=[])]}, "empty targets"),
        ({"quests": [_valid_quest(pmcids=["NOT_A_PMC"])]}, "invalid target PMCID"),
        ({"quests": [_valid_quest(pmcids=["PMC1", "PMC1"])]}, "duplicate target PMCID"),
        ({"quests": [_valid_quest(status="bogus")]}, "status"),
        ({"quests": [_valid_quest(goal_count=0)]}, "goal_count"),
        ({"quests": [_valid_quest(goal_count=99)]}, "cannot exceed target count"),
        ({"quests": [_valid_quest(goal_count=True)]}, "goal_count"),
        ({"quests": [_valid_quest(proposer="user@example.com")]}, "proposer"),
        ({"quests": [{k: v for k, v in _valid_quest().items() if k != "summary"}]}, "missing required fields"),
        ({"quests": [_valid_quest(extra_field="nope")]}, "unknown fields"),
    ],
)
def test_manifest_validation_fails_loudly(tmp_path: Path, bad_doc: Any, match: str) -> None:
    manifest = _write_quest_manifest(tmp_path / "quests.yaml", bad_doc)
    with pytest.raises(QuestError, match=match):
        load_quests(manifest)


def test_manifest_refuses_symlink(tmp_path: Path) -> None:
    target = _write_quest_manifest(tmp_path / "real.yaml", {"quests": [_valid_quest()]})
    link = tmp_path / "quests.yaml"
    link.symlink_to(target)
    with pytest.raises(QuestError, match="symbolic link"):
        load_quests(link)


def test_site_export_build_progress_completed_by_and_xss_escaping(
    tmp_path: Path,
    views_dir: Path,
    synth_reg: Registry,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    papers_root = tmp_path / "papers"
    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "dist"

    hostile_contrib = 'alice"<img src=x onerror=alert(1)>'
    hostile_reviewer = "bob<script>alert(2)</script>"
    hostile_title = 'Study <script>alert(3)</script> & "quotes"'

    e1 = _write_v04_entry(papers_root, "PMC9000101", contributor="fake_alice", title=hostile_title, n_claims=10)
    e2 = _write_v04_entry(papers_root, "PMC9000102", contributor="fake_bob", title="Second paper", n_claims=10)
    _write_valid_review(e1, "fake-carol", 7001)
    _write_valid_review(e2, "fake-dave", 7002)
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "Test User"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "user@example.org"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "papers"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-q", "-m", "Commit initial papers and reviews"], check=True)
    e3 = _write_v04_entry(papers_root, "PMC9000103", contributor=hostile_contrib, title="Third paper", n_claims=10)

    q_manifest = _write_quest_manifest(
        tmp_path / "quests.yaml",
        {
            "quests": [
                {
                    "slug": "active-quest",
                    "title": 'Active <script>alert("t")</script> Quest',
                    "summary": 'Summary with <img src=x onerror=alert("s")> & details.',
                    "status": "active",
                    "proposer": 'proposer"<svg onload=alert(1)>',
                    "goal_count": 3,
                    "pmcids": ["PMC9000101", "PMC9000999", "PMC9000998"],
                },
                {
                    "slug": "done-quest",
                    "title": "Completed Pathway Quest",
                    "summary": "All target papers are curated and reviewed.",
                    "status": "active",  # Auto-transitions to completed when 2/2 targets entered!
                    "proposer": "community_lead",
                    "goal_count": 2,
                    "pmcids": ["PMC9000102", "PMC9000103"],
                },
            ]
        },
    )

    q_ledger = tmp_path / "quest_completions.yaml"
    q_ledger.write_text("{}\n", encoding="utf-8")

    # Before freeze-quests runs, an active quest reaching goal_count remains active with no Completed-by wall
    pre_dir = tmp_path / "export_pre"
    pre_summary = export_site_data(
        [DISEASE], papers_root, views_dir, pre_dir, reg=synth_reg, quests_path=q_manifest, completions_path=q_ledger
    )
    assert pre_summary["quests"] == {"file": "quests.json", "total": 2, "active": 2, "completed": 0, "archived": 0}
    pre_doc = json.loads((pre_dir / "quests.json").read_text(encoding="utf-8"))
    pre_done = {q["slug"]: q for q in pre_doc["quests"]}["done-quest"]
    assert pre_done["status"] == "active"
    assert pre_done["completed_at"] is None
    assert "<h4>Completed by</h4>" not in web_build._render_quest_card(pre_done)

    # freeze-quests CLI records newly completed active quest into the immutable ledger
    with monkeypatch.context() as mp:
        mp.setattr(Registry, "load", classmethod(lambda cls, **_kw: synth_reg))
        rc_freeze = cli.main(
            [
                "freeze-quests",
                "--papers-root",
                str(papers_root),
                "--quests-file",
                str(q_manifest),
                "--completions-file",
                str(q_ledger),
                "--json",
            ]
        )
    assert rc_freeze == 0
    freeze_payload = json.loads(capsys.readouterr().out)
    assert freeze_payload["frozen_now"] == ["done-quest"]
    assert freeze_payload["changed"] is True

    summary = export_site_data(
        [DISEASE], papers_root, views_dir, exp_dir, reg=synth_reg, quests_path=q_manifest, completions_path=q_ledger
    )
    assert summary["quests"] == {"file": "quests.json", "total": 2, "active": 1, "completed": 1, "archived": 0}

    # Validate index.json and quests.json strictly against site_export.schema.json
    schema_raw = json.loads(SITE_SCHEMA.read_text(encoding="utf-8"))
    for def_name, fname in (("siteIndex", "index.json"), ("questsSummary", "quests.json")):
        sub = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$defs": schema_raw["$defs"],
            "$ref": f"#/$defs/{def_name}",
        }
        Draft202012Validator.check_schema(sub)
        doc = json.loads((exp_dir / fname).read_text(encoding="utf-8"))
        assert list(Draft202012Validator(sub).iter_errors(doc)) == []

    q_doc = json.loads((exp_dir / "quests.json").read_text(encoding="utf-8"))
    by_slug = {q["slug"]: q for q in q_doc["quests"]}
    assert by_slug["active-quest"]["status"] == "active"
    assert (by_slug["active-quest"]["completed"], by_slug["active-quest"]["total"]) == (1, 3)
    assert [c["contributor"] for c in by_slug["active-quest"]["completed_by"]] == ["fake_alice", "fake-carol"]

    assert by_slug["done-quest"]["status"] == "completed"
    assert (by_slug["done-quest"]["completed"], by_slug["done-quest"]["total"]) == (2, 2)
    wall_handles = {c["contributor"] for c in by_slug["done-quest"]["completed_by"]}
    assert wall_handles == {"fake_bob", hostile_contrib, "fake-dave"}

    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-10 12:00 UTC",
        site_url="https://agents4bio.com",
        github_repo="Harlan144/Agents4Bio",
        papers_root=papers_root,
    )

    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    quests_html = (site_dir / "quests" / "index.html").read_text(encoding="utf-8")
    sitemap_xml = (site_dir / "sitemap.xml").read_text(encoding="utf-8")

    # Homepage compact active-quest progress bar linking cleanly to /quests/
    assert "data-home-quest-card" in home_html
    assert 'data-quest-slug="active-quest"' in home_html
    assert "1 / 3" in home_html
    assert 'href="quests/index.html"' in home_html
    assert '<div class="progress-seg-done" style="width:33.3%;"></div>' in home_html

    # /quests/ page lists active + completed quests, target links, and Completed by wall
    assert "<h1>Missions &amp; Quests</h1>" in quests_html
    assert "propose-quest.yml" in quests_html
    assert "1 / 3" in quests_html
    assert "2 / 2" in quests_html
    assert "https://pmc.ncbi.nlm.nih.gov/articles/PMC9000999/" in quests_html
    assert "<h4>Completed by</h4>" in quests_html

    done_card = quests_html.split('data-quest-slug="done-quest"', 1)[1].split("</article>", 1)[0]
    wall_block = done_card.split("data-completed-by", 1)[1]
    assert "fake_bob" in wall_block
    assert "fake-dave" in wall_block
    assert html.escape(hostile_contrib, quote=True) in wall_block

    # Strict XSS escaping for hostile reviewer & paper fields rendered directly
    hostile_summary = summarize_quests(
        [_valid_quest(slug="xss-quest", title=hostile_title, summary=hostile_title, status="active", pmcids=["PMC9000101"])],
        papers_by_id={
            "PMC9000101": {
                "paper_id": "PMC9000101",
                "title": hostile_title,
                "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC9000101/",
                "entry_rel": None,
                "contributor": hostile_contrib,
            }
        },
        reviews_by_paper={"PMC9000101": {"reviews": [{"reviewer": hostile_reviewer}]}},
    )
    hostile_card = web_build._render_quest_card(hostile_summary["quests"][0])
    assert "<script>alert" not in hostile_card
    assert "<img src=x onerror=" not in hostile_card
    assert html.escape(hostile_reviewer, quote=True) in hostile_card
    assert html.escape(hostile_title, quote=True) in hostile_card

    # Strict XSS escaping: raw hostile tags never appear unescaped on / or /quests/
    for page_txt in (home_html, quests_html):
        assert "<script>alert" not in page_txt
        assert "<img src=x onerror=" not in page_txt
        assert "<svg onload=" not in page_txt
    assert html.escape('Active <script>alert("t")</script> Quest', quote=True) in quests_html
    # _clean_title strips HTML-like tags at export time and web.build escapes remaining special chars
    assert html.escape('Study alert(3) & "quotes"', quote=True) in quests_html
    assert "https://agents4bio.com/quests/" in sitemap_xml


def test_find_papers_quest_cli_and_unknown_fail_loud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    papers_root = tmp_path / "papers"
    _write_v04_entry(papers_root, "PMC9000201", contributor="fake_alice")

    q_manifest = _write_quest_manifest(
        tmp_path / "quests.yaml",
        {
            "quests": [
                _valid_quest(
                    slug="demo-quest",
                    title="Demo Quest",
                    goal_count=2,
                    pmcids=["PMC9000201", "PMC9000202"],
                ),
                _valid_quest(
                    slug="old-quest",
                    status="archived",
                    pmcids=["PMC9000203"],
                ),
            ]
        },
    )
    monkeypatch.setattr(quests, "QUESTS_FILE", q_manifest)
    monkeypatch.setattr(
        paper_search,
        "_page",
        lambda query, cursor, size: {
            "hitCount": 1,
            "resultList": {"result": [_epmc_rec("PMC9000202", title="Open target paper")]},
        },
    )

    rc = cli.main(["find-papers", "--quest", "demo-quest", "--papers-root", str(papers_root), "--offline", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "quest"
    assert payload["quest"]["slug"] == "demo-quest"
    assert payload["quest"]["entered"] == 1
    assert payload["quest"]["remaining"] == 1
    assert [p["pmcid"] for p in payload["papers"] if p["status"] == "open"] == ["PMC9000202"]

    rc_text = cli.main(["find-papers", "--quest", "demo-quest", "--papers-root", str(papers_root), "--offline"])
    assert rc_text == 0
    out_text = capsys.readouterr().out
    assert "quest: demo-quest" in out_text
    assert "PMC9000202" in out_text

    # Unknown quest fails loudly
    rc_bad = cli.main(["find-papers", "--quest", "no-such-quest", "--papers-root", str(papers_root), "--offline"])
    assert rc_bad == 2
    assert "unknown quest 'no-such-quest'" in capsys.readouterr().err

    # Archived quest fails loudly
    rc_arch = cli.main(["find-papers", "--quest", "old-quest", "--papers-root", str(papers_root), "--offline"])
    assert rc_arch == 2
    assert "archived" in capsys.readouterr().err


def test_next_quest_cli_fallback_online_and_fail_loud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    papers_root = tmp_path / "papers"
    _write_v04_entry(papers_root, "PMC9000301", contributor="fake_alice")

    q_manifest = _write_quest_manifest(
        tmp_path / "quests.yaml",
        {
            "quests": [
                _valid_quest(
                    slug="next-quest",
                    title="Next Quest",
                    pmcids=["PMC9000301", "PMC9000302"],
                )
            ]
        },
    )
    monkeypatch.setattr(quests, "QUESTS_FILE", q_manifest)

    # Unknown quest slug fails loudly with exit code 2 without invoking fallback
    called: list[bool] = []
    monkeypatch.setattr(desk_client, "DESK_ORIGIN", "")
    rc_bad = desk_client.next_paper(
        type("Args", (), {"cmd": "next", "set": "starter", "quest": "missing-quest", "papers_root": str(papers_root)})(),
        lambda: called.append(True) or 0,
    )
    assert rc_bad == 2
    assert called == []
    assert "unknown quest 'missing-quest'" in capsys.readouterr().err

    # CLI offline fallback delegates --quest to find-papers --quest
    def _raise_upstream_unavailable(*_args: object, **_kwargs: object) -> object:
        raise paper_search._UpstreamUnavailable("offline test")

    monkeypatch.setattr(paper_search, "_github", _raise_upstream_unavailable)
    monkeypatch.setattr(
        paper_search,
        "_page",
        lambda query, cursor, size: {
            "hitCount": 1,
            "resultList": {"result": [_epmc_rec("PMC9000302", title="Quest target for next")]},
        },
    )
    monkeypatch.setattr(desk_client, "STATE_FILE", tmp_path / "desk_state.json")
    rc_fb = cli.main(["next", "--quest", "next-quest", "--papers-root", str(papers_root), "--json"])
    assert rc_fb == 0
    fb_out = json.loads(capsys.readouterr().out)
    assert fb_out["mode"] == "quest"
    assert fb_out["quest"]["slug"] == "next-quest"
    assert [p["pmcid"] for p in fb_out["papers"]] == ["PMC9000302"]

    # Online desk path selects an unentered target PMCID from the quest
    seen_bodies: list[dict[str, Any]] = []
    monkeypatch.setattr(desk_client, "DESK_ORIGIN", "https://desk.example.test")
    monkeypatch.setattr(desk_client, "_read_key", lambda: "a" * desk_client.KEY_HEX)
    monkeypatch.setattr(
        desk_client,
        "_call",
        lambda path, body, key=None: seen_bodies.append(body)
        or {
            "paper": body["paper"],
            "title": "Quest target for next",
            "lease_id": "b" * desk_client.LEASE_ID_HEX,
            "expires_at": 2_000_000_000,
            "max_until": 2_000_003_600,
            "beat_every": 900,
            "set": "starter",
        },
    )
    monkeypatch.setattr(desk_client, "_local_check", lambda pmcid, root: (None, "Quest target for next"))
    rc_online = cli.main(["next", "--quest", "next-quest", "--papers-root", str(papers_root), "--json"])
    assert rc_online == 0
    online_out = json.loads(capsys.readouterr().out)
    assert seen_bodies == [{"set": "starter", "paper": "PMC9000302"}]
    assert online_out["paper"] == "PMC9000302"
    assert online_out["quest"] == "next-quest"
    assert online_out["reason"] == "quest_paper"

    # Incompatible flags fail loudly
    rc_rev = cli.main(["next", "--quest", "next-quest", "--review", "--papers-root", str(papers_root)])
    assert rc_rev == 2
    assert "--quest cannot be used together" in capsys.readouterr().err

    rc_outside = cli.main(["next", "--quest", "next-quest", "--paper", "PMC9999999", "--papers-root", str(papers_root)])
    assert rc_outside == 2
    assert "not in quest 'next-quest'" in capsys.readouterr().err


def test_propose_quest_issue_template_is_valid() -> None:
    assert ISSUE_TEMPLATE.is_file()
    doc = yaml.safe_load(ISSUE_TEMPLATE.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    assert isinstance(doc.get("name"), str) and doc["name"].strip()
    assert isinstance(doc.get("description"), str) and doc["description"].strip()
    assert isinstance(doc.get("title"), str) and doc["title"].strip()
    assert isinstance(doc.get("labels"), list) and "quest-proposal" in doc["labels"]
    body = doc.get("body")
    assert isinstance(body, list)
    ids = {item["id"]: item for item in body if isinstance(item, dict) and "id" in item}
    for req_id in ("slug", "summary", "target_pmcid_list", "goal_count", "rationale"):
        assert req_id in ids, f"missing field {req_id!r} in propose-quest.yml"
    assert ids["slug"]["validations"]["required"] is True
    assert ids["summary"]["validations"]["required"] is True
    assert ids["target_pmcid_list"]["validations"]["required"] is True
    assert ids["rationale"]["validations"]["required"] is True


def test_manifest_strict_validation_caps_syntax_duplicates_and_completed_freeze(tmp_path: Path) -> None:
    # q01 (control chars), q02 (length caps), q03 (proposer paths), q07 (query syntax), B2/F1 (completed freeze)
    excl_handle = sorted(web_build.LEADERBOARD_EXCLUDED_CONTRIBUTORS)[0]
    cases: list[tuple[dict[str, Any], str]] = [
        (_valid_quest(title="Bad\x07title"), "control characters"),
        (_valid_quest(title="T" * 161), "exceeds 160"),
        (_valid_quest(summary="S" * 601), "exceeds 600"),
        (_valid_quest(proposer="P" * 81), "exceeds 80"),
        (_valid_quest(proposer="org/user"), "proposer"),
        (_valid_quest(proposer="org\\user"), "proposer"),
        (_valid_quest(query='("mTOR" AND'), "query"),
        (_valid_quest(query='"unclosed'), "query"),
        (_valid_quest(query="extra)"), "query"),
        (_valid_quest(status="completed"), "completed_at and completed_by"),
        (
            _valid_quest(status="completed", completed_at="2026-12-10"),
            "completed_at and completed_by",
        ),
        (
            _valid_quest(status="active", completed_at="2026-12-10", completed_by=[]),
            "must not carry",
        ),
        (
            _valid_quest(status="completed", completed_at="not-a-date", completed_by=[]),
            "valid ISO date",
        ),
        (
            _valid_quest(
                status="completed",
                completed_at="2026-12-10",
                completed_by=[{"contributor": excl_handle, "papers": 1, "reviews": 0}],
            ),
            "excluded maintainer",
        ),
        (
            _valid_quest(
                status="completed",
                completed_at="2026-12-10",
                completed_by=[
                    {"contributor": "fake_ann", "papers": 1, "reviews": 0},
                    {"contributor": "FAKE_ANN", "papers": 0, "reviews": 1},
                ],
            ),
            "duplicate contributor",
        ),
        (
            _valid_quest(
                status="completed",
                completed_at="2026-12-10",
                completed_by=[{"contributor": "fake_ann", "papers": 0, "reviews": 0}],
            ),
            "papers \\+ reviews >= 1",
        ),
        (
            _valid_quest(
                status="completed",
                completed_at="2026-12-10",
                completed_by=[{"contributor": "fake_ann", "papers": 3, "reviews": 0}],
            ),
            "exceeds target count",
        ),
    ]
    for bad_q, match in cases:
        manifest = _write_quest_manifest(tmp_path / "bad.yaml", {"quests": [bad_q]})
        with pytest.raises(QuestError, match=match):
            load_quests(manifest)

    # F2: duplicate mapping keys in YAML must fail loudly instead of last-wins
    dup_yaml = tmp_path / "dup_keys.yaml"
    dup_yaml.write_text(
        "quests:\n"
        "  - slug: dup-keys\n"
        "    title: T\n"
        "    summary: S\n"
        "    status: active\n"
        "    proposer: fake-p\n"
        "    pmcids: [PMC9000001, PMC9000002]\n"
        "    pmcids: [PMC9000003]\n",
        encoding="utf-8",
    )
    with pytest.raises(QuestError, match="duplicate key"):
        load_quests(dup_yaml)

    # Valid frozen completed quest with empty community wall loads cleanly
    ok_manifest = _write_quest_manifest(
        tmp_path / "ok.yaml",
        {
            "quests": [
                _valid_quest(
                    status="completed",
                    completed_at="2026-12-10",
                    completed_by=[],
                )
            ]
        },
    )
    loaded = load_quests(ok_manifest)
    assert loaded[0]["completed_at"] == "2026-12-10"
    assert loaded[0]["completed_by"] == []


def test_wall_excludes_maintainers_freezes_on_completion_and_kills_summary_mutants(tmp_path: Path) -> None:
    excl_handle = sorted(web_build.LEADERBOARD_EXCLUDED_CONTRIBUTORS)[0]

    # B1: Maintainer handles are excluded from both "Completed by" and "Contributors so far" walls
    # while remaining visible on per-target attribution and proposer.
    papers_b1 = {
        "PMC9500001": {
            "paper_id": "PMC9500001",
            "title": "Maintainer paper",
            "url": None,
            "entry_rel": None,
            "contributor": excl_handle,
        },
        "PMC9500002": {
            "paper_id": "PMC9500002",
            "title": "Community paper",
            "url": None,
            "entry_rel": None,
            "contributor": "fake_ann",
        },
    }
    reviews_b1 = {
        "PMC9500002": {
            "reviews": [
                {"reviewer": excl_handle},
                {"reviewer": "fake_rev"},
                {"reviewer": "Fake_Rev"},  # q12: case-variant duplicate reviewer on same target
            ]
        }
    }
    q_active = _valid_quest(
        slug="b1-active",
        proposer=excl_handle,
        goal_count=3,
        pmcids=["PMC9500001", "PMC9500002", "PMC9500003"],
    )
    res_active = summarize_quests([q_active], papers_by_id=papers_b1, reviews_by_paper=reviews_b1)["quests"][0]
    assert [r["contributor"] for r in res_active["completed_by"]] == ["fake_ann", "fake_rev"]
    assert res_active["completed_by"][1]["reviews"] == 1
    assert res_active["targets"][1]["reviewers"] == [excl_handle, "fake_rev"]
    assert res_active["targets"][0]["contributor"] == excl_handle
    active_card = web_build._render_quest_card(res_active)
    wall_so_far = active_card.split("data-quest-contributors", 1)[1].casefold()
    assert excl_handle.casefold() not in wall_so_far
    assert "omitted from this wall" in wall_so_far

    # q13: wall is sorted by total contributions descending, then papers, then handle
    q_sort = _valid_quest(slug="sort-q", goal_count=3, pmcids=["PMC9500001", "PMC9500002", "PMC9500003"])
    papers_sort = {
        "PMC9500001": {"paper_id": "PMC9500001", "title": "P1", "url": None, "entry_rel": None, "contributor": "fake_ann"},
        "PMC9500002": {"paper_id": "PMC9500002", "title": "P2", "url": None, "entry_rel": None, "contributor": "fake_zeta"},
        "PMC9500003": {"paper_id": "PMC9500003", "title": "P3", "url": None, "entry_rel": None, "contributor": "fake_zeta"},
    }
    res_sort = summarize_quests([q_sort], papers_by_id=papers_sort)["quests"][0]
    assert [r["contributor"] for r in res_sort["completed_by"]] == ["fake_zeta", "fake_ann"]

    # B2: summarize_quests NEVER mutates input quest dicts; unfrozen active quests stay active until persisted
    q_freeze = _valid_quest(slug="freeze-me", goal_count=2, pmcids=["PMC9500001", "PMC9500002"])
    q_freeze_snapshot = copy.deepcopy(q_freeze)
    both = {
        "PMC9500001": {"paper_id": "PMC9500001", "title": "P1", "url": None, "entry_rel": None, "contributor": "fake_ann"},
        "PMC9500002": {"paper_id": "PMC9500002", "title": "P2", "url": None, "entry_rel": None, "contributor": "fake_ben"},
    }
    ledger_path = tmp_path / "quest_completions.yaml"
    ledger_path.write_text("{}\n", encoding="utf-8")

    unfrozen = summarize_quests([q_freeze], papers_by_id=both, completions_path=ledger_path)["quests"][0]
    assert q_freeze == q_freeze_snapshot
    assert unfrozen["status"] == "active"
    assert unfrozen["completed_at"] is None
    assert "<h4>Completed by</h4>" not in web_build._render_quest_card(unfrozen)

    # q11: below goal_count does not freeze; reaching goal_count freezes atomically into ledger
    not_yet = freeze_completed_quests(
        [copy.deepcopy(q_freeze)],
        papers_by_id={"PMC9500001": both["PMC9500001"]},
        completions_path=ledger_path,
    )
    assert not_yet["frozen_now"] == []
    assert not_yet["changed"] is False

    frozen_res = freeze_completed_quests(
        [copy.deepcopy(q_freeze)],
        papers_by_id=both,
        completions_path=ledger_path,
        completed_at="2025-11-15",
    )
    assert frozen_res["frozen_now"] == ["freeze-me"]
    assert frozen_res["changed"] is True

    # Fresh reloads across late reviews and dropped entries keep status, completed_at, and wall immutable
    s0 = summarize_quests([copy.deepcopy(q_freeze)], papers_by_id=both, completions_path=ledger_path)["quests"][0]
    assert s0["status"] == "completed"
    assert s0["completed_at"] == "2025-11-15"
    assert [r["contributor"] for r in s0["completed_by"]] == ["fake_ann", "fake_ben"]

    late_revs = {"PMC9500001": {"reviews": [{"reviewer": "fake_late"}]}}
    s1 = summarize_quests(
        [copy.deepcopy(q_freeze)], papers_by_id=both, reviews_by_paper=late_revs, completions_path=ledger_path
    )["quests"][0]
    assert s1["completed_at"] == "2025-11-15"
    assert [r["contributor"] for r in s1["completed_by"]] == ["fake_ann", "fake_ben"]

    s2 = summarize_quests(
        [copy.deepcopy(q_freeze)], papers_by_id={"PMC9500002": both["PMC9500002"]}, completions_path=ledger_path
    )["quests"][0]
    assert s2["status"] == "completed"
    assert s2["completed"] == 2
    assert s2["pct"] == 100.0
    assert s2["completed_at"] == "2025-11-15"
    assert [r["contributor"] for r in s2["completed_by"]] == ["fake_ann", "fake_ben"]

    # Subsequent freeze_completed_quests never overwrites or deletes an already-recorded slug
    rerun_res = freeze_completed_quests(
        [copy.deepcopy(q_freeze)],
        papers_by_id={"PMC9500002": both["PMC9500002"]},
        reviews_by_paper=late_revs,
        completions_path=ledger_path,
        completed_at="2099-01-01",
    )
    assert rerun_res["frozen_now"] == []
    assert rerun_res["already_frozen"] == ["freeze-me"]
    assert rerun_res["changed"] is False
    assert load_quest_completions(ledger_path)["freeze-me"]["completed_at"] == "2025-11-15"

    # q10 + B2: explicit frozen completed quest keeps completed status even if one target drops out
    q_manifest_frozen = _valid_quest(
        slug="frozen-manifest",
        status="completed",
        completed_at="2026-12-10",
        completed_by=[{"contributor": "fake_ann", "papers": 2, "reviews": 0}],
        goal_count=2,
        pmcids=["PMC9500001", "PMC9500002"],
    )
    sf = summarize_quests([q_manifest_frozen], papers_by_id={"PMC9500002": both["PMC9500002"]})["quests"][0]
    assert sf["status"] == "completed"
    assert sf["completed"] == 2
    assert [r["contributor"] for r in sf["completed_by"]] == ["fake_ann"]

    # F1: manifest completed without frozen record fails loudly even if partial or full
    with pytest.raises(QuestError, match="requires frozen completed_at and completed_by"):
        summarize_quests(
            [_valid_quest(status="completed", goal_count=2, pmcids=["PMC9500001", "PMC9500002"])],
            papers_by_id={"PMC9500001": both["PMC9500001"]},
        )

    # q14 (archived status preserved) and q15 (completed capped at goal_count)
    q_arch = _valid_quest(slug="arch-q", status="archived", goal_count=1, pmcids=["PMC9500001", "PMC9500002"])
    arch_sum = summarize_quests([q_arch], papers_by_id=both)
    assert arch_sum["counts"]["archived"] == 1
    assert arch_sum["counts"]["active"] == 0
    assert arch_sum["quests"][0]["status"] == "archived"
    assert arch_sum["quests"][0]["completed"] == 1
    assert arch_sum["quests"][0]["pct"] == 100.0

    # F9: fail loudly on malformed review row, non-https URL, or empty paper_id in quests_summary
    with pytest.raises(QuestError, match="non-mapping review row"):
        summarize_quests(
            [_valid_quest()],
            papers_by_id={"PMC9000001": both["PMC9500001"]},
            reviews_by_paper={"PMC9000001": {"reviews": ["bad-row"]}},
        )
    with pytest.raises(QuestError, match="invalid url"):
        summarize_quests(
            [_valid_quest()],
            papers_by_id={"PMC9000001": {"paper_id": "PMC9000001", "title": "T", "url": "http://bad", "contributor": "fake_ann"}},
        )
    from a4b.site import quests_summary

    with pytest.raises(ValueError, match="empty paper_id"):
        quests_summary([{"paper_id": "", "paper": {"paper_id": ""}, "dir": str(tmp_path / "x")}])


def test_build_validation_cross_checks_fallback_and_kills_build_mutants(
    tmp_path: Path, views_dir: Path, synth_reg: Registry
) -> None:
    def _sample_quests_doc() -> dict[str, Any]:
        return {
            "schema_version": "0.1",
            "counts": {"total": 1, "active": 1, "completed": 0, "archived": 0},
            "quests": [
                {
                    "slug": "valid-q",
                    "title": "Valid Q",
                    "summary": "Valid summary",
                    "proposer": "fake-p",
                    "manifest_status": "active",
                    "status": "active",
                    "completed": 0,
                    "total": 1,
                    "entered_count": 0,
                    "pct": 0.0,
                    "completed_at": None,
                    "pmcids": ["PMC9000001"],
                    "targets": [
                        {
                            "pmcid": "PMC9000001",
                            "status": "open",
                            "title": None,
                            "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC9000001/",
                            "entry_rel": None,
                            "contributor": None,
                            "reviewers": [],
                        }
                    ],
                    "completed_by": [],
                }
            ],
        }

    # b07: demo paper ID rejected
    d_demo = _sample_quests_doc()
    d_demo["quests"][0]["pmcids"] = ["PMC0000001"]
    d_demo["quests"][0]["targets"][0]["pmcid"] = "PMC0000001"
    with pytest.raises(ValueError, match="demo paper"):
        web_build._validate_quests_doc(d_demo, REPO_ROOT)

    # b08: unsafe entry_rel rejected
    d_rel = _sample_quests_doc()
    d_rel["quests"][0]["targets"][0]["entry_rel"] = "papers/../secret"
    with pytest.raises(ValueError, match="unsafe entry_rel"):
        web_build._validate_quests_doc(d_rel, REPO_ROOT)

    # b09: unsafe target URL rejected
    d_url = _sample_quests_doc()
    d_url["quests"][0]["targets"][0]["url"] = "https://example.com/has space"
    with pytest.raises(ValueError, match="unsafe target url"):
        web_build._validate_quests_doc(d_url, REPO_ROOT)

    # b10: duplicate slug rejected
    d_dup = _sample_quests_doc()
    d_dup["counts"] = {"total": 2, "active": 2, "completed": 0, "archived": 0}
    d_dup["quests"].append(json.loads(json.dumps(d_dup["quests"][0])))
    with pytest.raises(ValueError, match="duplicate quest slug"):
        web_build._validate_quests_doc(d_dup, REPO_ROOT)

    # F11: cross-checks on completed <= total, pct, status, and excluded wall handles
    d_pct = _sample_quests_doc()
    d_pct["quests"][0]["pct"] = 50.0
    with pytest.raises(ValueError, match="pct"):
        web_build._validate_quests_doc(d_pct, REPO_ROOT)

    d_over = _sample_quests_doc()
    d_over["quests"][0]["completed"] = 2
    with pytest.raises(ValueError, match="exceeds total"):
        web_build._validate_quests_doc(d_over, REPO_ROOT)

    d_done_bad = _sample_quests_doc()
    d_done_bad["counts"] = {"total": 1, "active": 0, "completed": 1, "archived": 0}
    d_done_bad["quests"][0]["status"] = "completed"
    with pytest.raises(ValueError, match="completed == total"):
        web_build._validate_quests_doc(d_done_bad, REPO_ROOT)

    # b14: unsafe quests filename in index.json rejected by load_checked_export
    papers_root = tmp_path / "papers"
    _write_v04_entry(papers_root, "PMC9000401", contributor="fake_alice")
    exp_dir = tmp_path / "export"
    export_site_data([DISEASE], papers_root, views_dir, exp_dir, reg=synth_reg)
    idx_path = exp_dir / "index.json"
    idx_doc = json.loads(idx_path.read_text(encoding="utf-8"))
    for bad_fname in ("../evil.json", "index.json"):
        bad_idx = dict(idx_doc)
        bad_idx["quests"] = bad_fname
        idx_path.write_text(json.dumps(bad_idx), encoding="utf-8")
        with pytest.raises(ValueError, match="not a safe plain .json filename"):
            web_build.load_checked_export(exp_dir, REPO_ROOT)

    # F11 + F8: fallback _resolve_quests_doc validates output, and neutral wording renders cleanly
    idx_doc.pop("quests", None)
    idx_path.write_text(json.dumps(idx_doc), encoding="utf-8")
    (exp_dir / "quests.json").unlink()
    loaded_exp = web_build.load_checked_export(exp_dir, REPO_ROOT)
    assert loaded_exp["quests"] is None
    only_active = _write_quest_manifest(
        tmp_path / "active_only.yaml",
        {"quests": [_valid_quest(slug="open-only", pmcids=["PMC9000499"])]},
    )
    resolved_fb = web_build._resolve_quests_doc(loaded_exp, REPO_ROOT, quests_path=only_active)
    assert resolved_fb["counts"]["active"] == 1
    quests_html = web_build._render_quests_body(resolved_fb)
    assert "No target papers entered yet." in quests_html
    assert "No completed quests yet." in quests_html
    assert "Be the first" not in quests_html
    hero_html = web_build._render_quests_hero(resolved_fb)
    assert "frozen Completed-by wall" in hero_html
    assert "Finish every target paper" not in hero_html


def test_quest_cli_missing_papers_root_archived_auto_mode_no_open_and_search_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    papers_root = tmp_path / "papers"
    papers_root.mkdir()
    _write_v04_entry(papers_root, "PMC9000601", contributor="fake_alice")

    q_manifest = _write_quest_manifest(
        tmp_path / "quests.yaml",
        {
            "quests": [
                _valid_quest(
                    slug="open-q",
                    goal_count=2,
                    pmcids=["PMC9000601", "PMC9000602", "PMC9000603"],
                ),
                _valid_quest(
                    slug="full-q",
                    goal_count=1,
                    pmcids=["PMC9000601"],
                ),
                _valid_quest(
                    slug="arch-q",
                    status="archived",
                    pmcids=["PMC9000602"],
                ),
            ]
        },
    )
    monkeypatch.setattr(quests, "QUESTS_FILE", q_manifest)
    monkeypatch.setattr(desk_client, "STATE_FILE", tmp_path / "desk_state.json")

    # s02: remaining respects goal_count rather than len(pmcids); s03: limit > MAX_LIMIT refused
    monkeypatch.setattr(
        paper_search,
        "_page",
        lambda query, cursor, size: {
            "hitCount": 2,
            "resultList": {"result": [_epmc_rec("PMC9000602"), _epmc_rec("PMC9000603")]},
        },
    )
    res_s02 = paper_search.search_quest("open-q", 10, papers_root, upstream=False, quests_path=q_manifest)
    assert res_s02["quest"]["goal_count"] == 2
    assert res_s02["quest"]["entered"] == 1
    assert res_s02["quest"]["remaining"] == 1
    with pytest.raises(paper_search.SearchError, match="at most"):
        paper_search.search_quest(
            "open-q", paper_search.MAX_LIMIT + 1, papers_root, upstream=False, quests_path=q_manifest
        )

    # F3: missing papers_root refuses before calling desk
    desk_calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(desk_client, "DESK_ORIGIN", "https://desk.example.test")
    monkeypatch.setattr(desk_client, "_read_key", lambda: "a" * desk_client.KEY_HEX)
    monkeypatch.setattr(
        desk_client,
        "_call",
        lambda path, body, key=None: desk_calls.append((path, body))
        or {
            "paper": body["paper"],
            "title": "Quest target",
            "lease_id": "b" * desk_client.LEASE_ID_HEX,
            "expires_at": 2_000_000_000,
            "max_until": 2_000_003_600,
            "beat_every": 900,
            "set": "starter",
        },
    )
    monkeypatch.setattr(desk_client, "_local_check", lambda pmcid, root: (None, "Quest target"))
    out_missing = desk_client.next_lease(
        type(
            "Args",
            (),
            {"cmd": "next", "set": "starter", "quest": "open-q", "papers_root": str(tmp_path / "missing_root")},
        )(),
        lambda: 2,
    )
    assert out_missing["exit_code"] == 2
    assert "papers root not found" in out_missing["error"]
    assert desk_calls == []
    capsys.readouterr()

    # d01: archived quest refused by next --quest without contacting desk
    rc_arch = cli.main(["next", "--quest", "arch-q", "--papers-root", str(papers_root)])
    assert rc_arch == 2
    assert "archived" in capsys.readouterr().err
    assert desk_calls == []

    # d05: --quest disables auto_mode even when local unreviewed backlog >= threshold
    with monkeypatch.context() as mp:
        mp.setattr(desk_client, "DESK_ORIGIN", "")
        offline_fb: list[bool] = []
        out_offline_quest = desk_client.next_lease(
            type(
                "Args",
                (),
                {
                    "cmd": "next",
                    "set": "starter",
                    "quest": "open-q",
                    "papers_root": str(papers_root),
                    "login": "fake_reviewer",
                },
            )(),
            fallback=lambda: offline_fb.append(True) or 0,
            backlog_threshold=1,
            cadence=1,
        )
        assert offline_fb == [True]
        assert out_offline_quest["mode"] == "curate"
        assert out_offline_quest["auto_balanced"] is False
        assert out_offline_quest["reason"] == "desk_not_configured"
        assert not (tmp_path / "desk_state.json").exists()

    out_no_auto = desk_client.next_lease(
        type(
            "Args",
            (),
            {
                "cmd": "next",
                "set": "starter",
                "quest": "open-q",
                "papers_root": str(papers_root),
                "login": "fake_reviewer",
            },
        )(),
        backlog_threshold=1,
        cadence=1,
    )
    assert out_no_auto["exit_code"] == 0
    assert out_no_auto["mode"] == "curate"
    assert out_no_auto["auto_balanced"] is False
    assert out_no_auto["reason"] == "quest_paper"
    assert out_no_auto["paper"] == "PMC9000602"
    assert len(desk_calls) == 1

    # d06: when all quest targets are already entered, desk is not asked for a lease; fallback runs
    desk_calls.clear()
    fb_ran: list[bool] = []
    out_full = desk_client.next_lease(
        type("Args", (), {"cmd": "next", "set": "starter", "quest": "full-q", "papers_root": str(papers_root)})(),
        fallback=lambda: fb_ran.append(True) or 0,
    )
    assert desk_calls == []
    assert fb_ran == [True]
    assert out_full["fallback_used"] is True
    assert out_full["reason"] == "quest_no_open_targets"


def test_quest_completions_ledger_validation_symlinks_and_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    excl_handle = sorted(web_build.LEADERBOARD_EXCLUDED_CONTRIBUTORS)[0]

    # Symlink file and immediate symlink parent dir are refused, while symlinked higher ancestors load cleanly (F15)
    real_dir = tmp_path / "real_root" / "sub"
    real_dir.mkdir(parents=True)
    real_ledger = real_dir / "quest_completions.yaml"
    real_ledger.write_text("{}\n", encoding="utf-8")
    real_manifest = _write_quest_manifest(real_dir / "quests.yaml", {"quests": [_valid_quest()]})

    sym_ledger = tmp_path / "sym_completions.yaml"
    sym_ledger.symlink_to(real_ledger)
    with pytest.raises(QuestError, match="symbolic link"):
        load_quest_completions(sym_ledger)
    with pytest.raises(QuestError, match="symbolic link"):
        freeze_completed_quests(
            [_valid_quest(pmcids=["PMC9000001"])],
            papers_by_id={"PMC9000001": {"paper_id": "PMC9000001", "title": "T", "contributor": "fake_ann"}},
            completions_path=sym_ledger,
        )

    sym_dir = tmp_path / "sym_dir"
    sym_dir.symlink_to(real_dir)
    with pytest.raises(QuestError, match="symbolic link"):
        load_quest_completions(sym_dir / "quest_completions.yaml")

    sym_ancestor = tmp_path / "sym_ancestor"
    sym_ancestor.symlink_to(tmp_path / "real_root")
    assert load_quests(sym_ancestor / "sub" / "quests.yaml")[0]["slug"] == "alpha-mission"
    assert load_quest_completions(sym_ancestor / "sub" / "quest_completions.yaml") == {}

    # Missing ledger (default and non-default) fails loudly on load, freeze, and CLI (F17, l13, l14, l16)
    missing_ledger = tmp_path / "missing_completions.yaml"
    with pytest.raises(QuestError, match="not found"):
        load_quest_completions(missing_ledger)
    with pytest.raises(QuestError, match="not found"):
        freeze_completed_quests(
            [_valid_quest(pmcids=["PMC9000001"])],
            papers_by_id={"PMC9000001": {"paper_id": "PMC9000001", "title": "T", "contributor": "fake_ann"}},
            completions_path=missing_ledger,
            completed_at="2025-11-15",
        )
    with monkeypatch.context() as mp:
        mp.setattr(quests, "QUEST_COMPLETIONS_FILE", tmp_path / "missing_default.yaml")
        with pytest.raises(QuestError, match="not found"):
            freeze_completed_quests(
                [_valid_quest(pmcids=["PMC9000001"])],
                papers_by_id={"PMC9000001": {"paper_id": "PMC9000001", "title": "T", "contributor": "fake_ann"}},
                completions_path=None,
                completed_at="2025-11-15",
            )
    papers_cli = tmp_path / "papers_cli"
    _write_v04_entry(papers_cli, "PMC9000001", contributor="fake_ann")
    rc_err = cli.main(
        [
            "freeze-quests",
            "--papers-root",
            str(papers_cli),
            "--quests-file",
            str(real_manifest),
            "--completions-file",
            str(missing_ledger),
        ]
    )
    assert rc_err == 2
    assert "freeze-quests failed:" in capsys.readouterr().err

    # l02: freeze_completed_quests never records a quest whose manifest status is already completed
    completed_manifest_q = _valid_quest(
        slug="already-done",
        status="completed",
        completed_at="2025-11-10",
        completed_by=[{"contributor": "fake_ann", "papers": 1, "reviews": 0}],
        pmcids=["PMC9000001"],
    )
    l02_ledger = tmp_path / "l02_completions.yaml"
    l02_ledger.write_text("{}\n", encoding="utf-8")
    l02_res = freeze_completed_quests(
        [completed_manifest_q],
        papers_by_id={"PMC9000001": {"paper_id": "PMC9000001", "title": "T", "contributor": "fake_ann"}},
        completions_path=l02_ledger,
        completed_at="2025-11-15",
    )
    assert l02_res["frozen_now"] == []
    assert l02_res["changed"] is False
    assert load_quest_completions(l02_ledger) == {}

    # l05 & F16: no-op freeze never rewrites ledger (preserves bytes & inode); adding a record keeps header comments
    comment_ledger = tmp_path / "comment_completions.yaml"
    comment_ledger.write_text("# Quest completions ledger header\n{}\n", encoding="utf-8")
    before_bytes = comment_ledger.read_bytes()
    before_ino = comment_ledger.stat().st_ino
    noop_res = freeze_completed_quests(
        [_valid_quest(slug="still-open", goal_count=2, pmcids=["PMC9000001", "PMC9000002"])],
        papers_by_id={"PMC9000001": {"paper_id": "PMC9000001", "title": "T", "contributor": "fake_ann"}},
        completions_path=comment_ledger,
        completed_at="2025-11-15",
    )
    assert noop_res["changed"] is False
    assert comment_ledger.read_bytes() == before_bytes
    assert comment_ledger.stat().st_ino == before_ino

    add_res = freeze_completed_quests(
        [_valid_quest(slug="now-done", goal_count=1, pmcids=["PMC9000001"])],
        papers_by_id={"PMC9000001": {"paper_id": "PMC9000001", "title": "T", "contributor": "fake_ann"}},
        completions_path=comment_ledger,
        completed_at="2025-11-15",
    )
    assert add_res["frozen_now"] == ["now-done"]
    assert comment_ledger.read_text(encoding="utf-8").startswith("# Quest completions ledger header\n")

    # Duplicate YAML keys in quest_completions.yaml fail loudly
    dup_ledger = tmp_path / "dup_completions.yaml"
    dup_ledger.write_text(
        "q-one:\n"
        "  completed_at: '2025-11-15'\n"
        "  goal_count: 1\n"
        "  pmcids: [PMC9000001]\n"
        "  completed_by: []\n"
        "q-one:\n"
        "  completed_at: '2025-11-16'\n"
        "  goal_count: 1\n"
        "  pmcids: [PMC9000001]\n"
        "  completed_by: []\n",
        encoding="utf-8",
    )
    with pytest.raises(QuestError, match="duplicate key"):
        load_quest_completions(dup_ledger)

    # Excluded maintainer, bad schema, invalid goal_count, and invalid completed_at are rejected
    bad_records: list[tuple[Any, str]] = [
        (["not-a-dict"], "mapping"),
        ({"BadSlug": {"completed_at": "2025-11-15", "goal_count": 1, "pmcids": ["PMC9000001"], "completed_by": []}}, "must match"),
        ({"q-one": {"completed_at": "2025-11-15", "goal_count": 1, "pmcids": ["PMC9000001"]}}, "missing required"),
        ({"q-one": {"completed_at": "2025-11-15", "goal_count": 1, "pmcids": ["PMC9000001"], "completed_by": [], "extra": 1}}, "unknown fields"),
        ({"q-one": {"completed_at": "2025-11-15", "goal_count": 2, "pmcids": ["PMC9000001"], "completed_by": []}}, "cannot exceed"),
        ({"q-one": {"completed_at": "bad-date", "goal_count": 1, "pmcids": ["PMC9000001"], "completed_by": []}}, "valid ISO"),
        (
            {
                "q-one": {
                    "completed_at": "2025-11-15",
                    "goal_count": 1,
                    "pmcids": ["PMC9000001"],
                    "completed_by": [{"contributor": excl_handle, "papers": 1, "reviews": 0}],
                }
            },
            "excluded maintainer",
        ),
    ]
    for bad_doc, match in bad_records:
        bad_path = tmp_path / "bad_completions.yaml"
        bad_path.write_text(yaml.safe_dump(bad_doc, sort_keys=False), encoding="utf-8")
        with pytest.raises(QuestError, match=match):
            load_quest_completions(bad_path)

    # F14: ledger vs manifest disagreements fail loudly; maintainer filtering is consistent across paths
    base_papers = {"PMC9000001": {"paper_id": "PMC9000001", "title": "P1", "url": None, "entry_rel": None, "contributor": "fake_ann"}}
    rec_ok = {
        "completed_at": "2025-11-15",
        "goal_count": 1,
        "pmcids": ["PMC9000001"],
        "completed_by": [
            {"contributor": excl_handle, "papers": 1, "reviews": 0},
            {"contributor": "fake_ann", "papers": 0, "reviews": 1},
        ],
    }
    sym_summary = summarize_quests([_valid_quest(pmcids=["PMC9000001"])], papers_by_id=base_papers, frozen_completions={"alpha-mission": rec_ok})["quests"][0]
    assert [r["contributor"] for r in sym_summary["completed_by"]] == ["fake_ann"]

    with pytest.raises(QuestError, match="unknown quest slug"):
        summarize_quests([_valid_quest(pmcids=["PMC9000001"])], papers_by_id=base_papers, frozen_completions={"alpha-mission": rec_ok, "orphan-slug": rec_ok})
    with pytest.raises(QuestError, match="disagrees with manifest goal_count"):
        summarize_quests([_valid_quest(goal_count=2, pmcids=["PMC9000001", "PMC9000002"])], papers_by_id=base_papers, frozen_completions={"alpha-mission": rec_ok})
    with pytest.raises(QuestError, match="disagree with manifest targets"):
        summarize_quests([_valid_quest(goal_count=1, pmcids=["PMC9000099"])], papers_by_id=base_papers, frozen_completions={"alpha-mission": rec_ok})
    with pytest.raises(QuestError, match="both manifest completion fields and completions ledger"):
        summarize_quests([completed_manifest_q], papers_by_id=base_papers, frozen_completions={"already-done": rec_ok})

    # _validate_quests_doc allows active quest at 100% before freeze (completed_at=None), refuses active with completed_at
    # F13: rendering an unfrozen quest at goal never emits Active pill or Work-this-quest hints
    unfrozen_full = {
        "schema_version": "0.1",
        "counts": {"total": 1, "active": 1, "completed": 0, "archived": 0},
        "quests": [
            {
                "slug": "unfrozen-full",
                "title": "Unfrozen Full",
                "summary": "Waiting for snapshot.",
                "proposer": "fake-p",
                "manifest_status": "active",
                "status": "active",
                "completed": 1,
                "total": 1,
                "entered_count": 1,
                "pct": 100.0,
                "completed_at": None,
                "pmcids": ["PMC9000001"],
                "targets": [
                    {
                        "pmcid": "PMC9000001",
                        "status": "entered",
                        "title": "Paper",
                        "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC9000001/",
                        "entry_rel": None,
                        "contributor": "fake_ann",
                        "reviewers": [],
                    }
                ],
                "completed_by": [{"contributor": "fake_ann", "papers": 1, "reviews": 0}],
            }
        ],
    }
    web_build._validate_quests_doc(unfrozen_full, REPO_ROOT)
    unfrozen_card = web_build._render_quest_card(unfrozen_full["quests"][0])
    assert "Work this quest" not in unfrozen_card
    assert ">Active<" not in unfrozen_card
    assert ">Goal reached<" in unfrozen_card
    home_goal_card = web_build._render_home_active_quest_card(unfrozen_full)
    assert "CLI:" not in home_goal_card
    assert "Goal reached" in home_goal_card

    unfrozen_full["quests"][0]["completed_at"] = "2025-11-15"
    with pytest.raises(ValueError, match="must not have completed_at"):
        web_build._validate_quests_doc(unfrozen_full, REPO_ROOT)

    # Export jobs stay read-only on main and check out full git history (fetch-depth: 0 on the export job itself)
    pages_raw = (REPO_ROOT / ".github" / "workflows" / "pages.yml").read_text(encoding="utf-8")
    assert "git push" not in pages_raw
    pages_doc = yaml.safe_load(pages_raw)
    export_jobs = [
        job
        for job in pages_doc["jobs"].values()
        if any("a4b export-site-data" in str(step.get("run", "")) for step in job.get("steps", []))
    ]
    assert len(export_jobs) == 1
    export_checkouts = [
        step
        for step in export_jobs[0]["steps"]
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert export_checkouts and export_checkouts[0].get("with", {}).get("fetch-depth") == 0

    health_doc = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "health_check.yml").read_text(encoding="utf-8"))
    health_export_jobs = [
        job
        for job in health_doc["jobs"].values()
        if any("a4b export-site-data" in str(step.get("run", "")) for step in job.get("steps", []))
    ]
    assert len(health_export_jobs) == 1
    health_checkouts = [
        step
        for step in health_export_jobs[0]["steps"]
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert health_checkouts and health_checkouts[0].get("with", {}).get("fetch-depth") == 0


def test_git_history_auto_freeze_and_shallow_fallback(
    tmp_path: Path, views_dir: Path, synth_reg: Registry
) -> None:
    repo = tmp_path / "git_repo"
    papers_root = repo / "papers"
    papers_root.mkdir(parents=True)

    def _git(*args: str, date_iso: str | None = None) -> None:
        env = dict(os.environ)
        if date_iso is not None:
            env["GIT_AUTHOR_DATE"] = date_iso
            env["GIT_COMMITTER_DATE"] = date_iso
        res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=False)
        assert res.returncode == 0, res.stderr

    _git("init")
    _git("config", "user.name", "Test User")
    _git("config", "user.email", "user@example.org")

    q_manifest = _write_quest_manifest(
        repo / "quests.yaml",
        {
            "quests": [
                _valid_quest(
                    slug="git-mission",
                    title="Git History Mission",
                    goal_count=2,
                    pmcids=["PMC9600001", "PMC9600002"],
                )
            ]
        },
    )
    q_ledger = repo / "quest_completions.yaml"
    q_ledger.write_text("{}\n", encoding="utf-8")

    # Commit 1 (2025-11-01): 1 of 2 targets entered -> still active
    e1 = _write_v04_entry(papers_root, "PMC9600001", contributor="fake_ann")
    _git("add", ".")
    _git("commit", "-m", "Add first quest paper", date_iso="2025-11-01T12:00:00Z")

    exp1 = tmp_path / "exp1"
    export_site_data([DISEASE], papers_root, views_dir, exp1, reg=synth_reg, quests_path=q_manifest, completions_path=q_ledger)
    q1 = json.loads((exp1 / "quests.json").read_text(encoding="utf-8"))["quests"][0]
    assert q1["status"] == "active"
    assert q1["completed"] == 1
    assert q1["completed_at"] is None

    # Commit 2 (2025-11-05): 2nd target entered + review on 1st -> automatically frozen at 2025-11-05
    e2 = _write_v04_entry(papers_root, "PMC9600002", contributor="fake_ben")
    _write_valid_review(e1, "fake-rev", 7011)
    _git("add", ".")
    _git("commit", "-m", "Reach quest goal", date_iso="2025-11-05T12:00:00Z")

    exp2 = tmp_path / "exp2"
    export_site_data([DISEASE], papers_root, views_dir, exp2, reg=synth_reg, quests_path=q_manifest, completions_path=q_ledger)
    q2 = json.loads((exp2 / "quests.json").read_text(encoding="utf-8"))["quests"][0]
    assert q2["status"] == "completed"
    assert q2["completed_at"] == "2025-11-05"
    assert {r["contributor"] for r in q2["completed_by"]} == {"fake_ann", "fake_ben", "fake-rev"}
    assert q_ledger.read_text(encoding="utf-8") == "{}\n"  # read-only export never mutates ledger

    site_dir = tmp_path / "dist2"
    web_build.build_first_slice(exp2, site_dir, repo_root=REPO_ROOT, papers_root=papers_root)
    q_html = (site_dir / "quests" / "index.html").read_text(encoding="utf-8")
    assert "<h4>Completed by</h4>" in q_html
    assert "Work this quest" not in q_html

    # Commit 3 (2025-11-10): late review + dropped entry do NOT alter frozen status, date, or wall
    _write_valid_review(e2, "fake-late", 7012)
    shutil.rmtree(e1)
    _git("add", "-A")
    _git("commit", "-m", "Late review and dropped entry", date_iso="2025-11-10T12:00:00Z")

    exp3 = tmp_path / "exp3"
    export_site_data([DISEASE], papers_root, views_dir, exp3, reg=synth_reg, quests_path=q_manifest, completions_path=q_ledger)
    q3 = json.loads((exp3 / "quests.json").read_text(encoding="utf-8"))["quests"][0]
    assert q3["status"] == "completed"
    assert q3["completed"] == 2
    assert q3["completed_at"] == "2025-11-05"
    assert {r["contributor"] for r in q3["completed_by"]} == {"fake_ann", "fake_ben", "fake-rev"}
    assert "fake-late" not in {r["contributor"] for r in q3["completed_by"]}

    # Shallow clone (--depth 1) skips git-history derivation so explicit ledger records control deterministically
    shallow_repo = tmp_path / "shallow_repo"
    clone = subprocess.run(
        ["git", "clone", "--depth", "1", f"file://{repo}", str(shallow_repo)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert clone.returncode == 0, clone.stderr
    assert derive_quest_completions_from_git(load_quests(q_manifest), shallow_repo / "papers") == {}


def test_git_history_access_statuses_and_excluded_entries(
    tmp_path: Path, views_dir: Path, synth_reg: Registry
) -> None:
    repo = tmp_path / "access_repo"
    papers_root = repo / "papers"
    papers_root.mkdir(parents=True)

    def _git(*args: str, date_iso: str | None = None) -> None:
        env = dict(os.environ)
        if date_iso is not None:
            env["GIT_AUTHOR_DATE"] = date_iso
            env["GIT_COMMITTER_DATE"] = date_iso
        res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=False)
        assert res.returncode == 0, res.stderr

    _git("init", "-b", "main")
    _git("config", "user.name", "Test User")
    _git("config", "user.email", "user@example.org")

    q_manifest = _write_quest_manifest(
        repo / "quests.yaml",
        {
            "quests": [
                _valid_quest(
                    slug="nonreuse-mission",
                    title="Non-reuse and Closed Access Mission",
                    goal_count=3,
                    pmcids=["PMC9610001", "PMC9610002", "PMC9610003"],
                ),
                _valid_quest(
                    slug="excluded-mission",
                    title="Excluded Entry Mission",
                    goal_count=2,
                    pmcids=["PMC9610001", "PMC9610004"],
                ),
            ]
        },
    )
    q_ledger = repo / "quest_completions.yaml"
    q_ledger.write_text("{}\n", encoding="utf-8")

    _write_v04_entry(papers_root, "PMC9610001", contributor="fake_ann")
    write_paper_entry(
        papers_root,
        "PMC9610002",
        schema_version="0.4",
        contributor="fake_ben",
        disease_id=DISEASE,
        disease_label="synthetic fixture condition A",
        access_status="free_to_read_no_reuse",
        license_str="CC-BY-NC-4.0",
        rests_on="figure",
        figure_or_table="Figure 1",
    )
    write_paper_entry(
        papers_root,
        "PMC9610003",
        schema_version="0.4",
        contributor="fake_cara",
        disease_id=DISEASE,
        disease_label="synthetic fixture condition A",
        access_status="closed_access",
        license_str="All rights reserved",
        rests_on="figure",
        figure_or_table="Figure 1",
    )
    write_paper_entry(
        papers_root,
        "PMC9610004",
        schema_version="0.4",
        contributor="fake_bad",
        disease_id=DISEASE,
        disease_label="synthetic fixture condition A",
        predicate="not_a_real_predicate",
    )
    _git("add", ".")
    _git("commit", "-m", "Add mixed-access and invalid entries", date_iso="2025-11-05T12:00:00Z")

    exp = tmp_path / "exp"
    export_site_data([DISEASE], papers_root, views_dir, exp, reg=synth_reg, quests_path=q_manifest, completions_path=q_ledger)
    q_by_slug = {q["slug"]: q for q in json.loads((exp / "quests.json").read_text(encoding="utf-8"))["quests"]}

    done = q_by_slug["nonreuse-mission"]
    assert done["status"] == "completed"
    assert done["completed"] == 3
    assert done["completed_at"] == "2025-11-05"
    assert {r["contributor"] for r in done["completed_by"]} == {"fake_ann", "fake_ben", "fake_cara"}

    excl = q_by_slug["excluded-mission"]
    assert excl["status"] == "active"
    assert excl["completed"] == 1
    assert excl["completed_at"] is None
    assert {t["pmcid"]: t["status"] for t in excl["targets"]} == {"PMC9610001": "entered", "PMC9610004": "open"}


def test_git_history_missing_history_fails_loudly_and_merge_review_demo_mutants(
    tmp_path: Path, views_dir: Path, synth_reg: Registry
) -> None:
    repo = tmp_path / "full_repo"
    papers_root = repo / "papers"
    papers_root.mkdir(parents=True)

    def _git(*args: str, date_iso: str | None = None, cwd: Path | None = None) -> None:
        env = dict(os.environ)
        if date_iso is not None:
            env["GIT_AUTHOR_DATE"] = date_iso
            env["GIT_COMMITTER_DATE"] = date_iso
        res = subprocess.run(
            ["git", "-C", str(cwd or repo), *args],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert res.returncode == 0, res.stderr

    _git("init", "-b", "main")
    _git("config", "user.name", "Test User")
    _git("config", "user.email", "user@example.org")

    q_manifest = _write_quest_manifest(
        tmp_path / "quests.yaml",
        {
            "quests": [
                _valid_quest(
                    slug="edge-mission",
                    title="Edge Case Mission",
                    goal_count=3,
                    pmcids=["PMC9620001", "PMC9620002", "PMC9620003"],
                ),
                _valid_quest(
                    slug="demo-mission",
                    title="Demo Exclusion Mission",
                    goal_count=1,
                    pmcids=["PMC0000001"],
                ),
            ]
        },
    )
    q_ledger = tmp_path / "quest_completions.yaml"
    q_ledger.write_text("{}\n", encoding="utf-8")

    # Commit 1 (2025-11-01): demo paper + target 1 (with deleted-later review and self-review and bad-filename review)
    # + target 2 contributed by excluded maintainer Harlan144.
    demo_dir = _write_v04_entry(papers_root, "PMC0000001", contributor="fake_demo")
    e1 = _write_v04_entry(papers_root, "PMC9620001", contributor="fake-ann")
    _write_valid_review(e1, "fake-deleted", 7101)
    _write_valid_review(e1, "fake-ann", 7102)  # self-review (matches contributor)
    bad_name_rev = _write_valid_review(e1, "fake-misnamed", 7103)
    bad_name_rev.rename(e1 / "reviews" / "wrong_filename.yaml")
    _write_v04_entry(papers_root, "PMC9620002", contributor="Harlan144")
    _git("add", ".")
    _git("commit", "-m", "Initial target and demo", date_iso="2025-11-01T12:00:00Z")

    # Commit 2 (2025-11-02): delete demo entry (so disk export is clean) and delete fake-deleted review
    shutil.rmtree(demo_dir)
    (e1 / "reviews" / "fake-deleted.yaml").unlink()
    _git("add", "-A")
    _git("commit", "-m", "Remove demo and retracted review", date_iso="2025-11-02T12:00:00Z")

    # Side branch adds final target 3 earlier (2025-11-03), main advances (2025-11-04), merge lands on 2025-11-06
    _git("checkout", "-b", "side")
    e3 = _write_v04_entry(papers_root, "PMC9620003", contributor="fake_ben")
    _write_valid_review(e3, "fake-keep", 7104)
    _git("add", ".")
    _git("commit", "-m", "Side adds final target", date_iso="2025-11-03T12:00:00Z")

    _git("checkout", "main")
    _write_v04_entry(papers_root, "PMC9620099", contributor="fake_other")
    _git("add", ".")
    _git("commit", "-m", "Unrelated paper on main", date_iso="2025-11-04T12:00:00Z")

    _git("merge", "--no-ff", "-m", "Merge side into main", "side", date_iso="2025-11-06T12:00:00Z")

    # Commit after goal while STILL at goal (3/3): late review must NOT move completed_at or enter wall
    _write_valid_review(e1, "fake-late-at-goal", 7105)
    _git("add", ".")
    _git("commit", "-m", "Late review while quest still at goal", date_iso="2025-11-09T12:00:00Z")

    # Direct derivation check: demo paper in history is never counted even after deleted from disk
    derived = derive_quest_completions_from_git(load_quests(q_manifest), papers_root, reg=synth_reg)
    assert "demo-mission" not in derived
    assert set(derived) == {"edge-mission"}
    edge_rec = derived["edge-mission"]
    assert edge_rec["completed_at"] == "2025-11-06"
    assert edge_rec["completed_by"] == [
        {"contributor": "fake-ann", "papers": 1, "reviews": 0},
        {"contributor": "fake_ben", "papers": 1, "reviews": 0},
        {"contributor": "fake-keep", "papers": 0, "reviews": 1},
    ]

    # Full export matches and rejects demo-mission staying active
    # Swap manifest to only edge-mission for disk export tests (including shallow and no-.git failure checks)
    _write_quest_manifest(
        q_manifest,
        {
            "quests": [
                _valid_quest(
                    slug="edge-mission",
                    title="Edge Case Mission",
                    goal_count=3,
                    pmcids=["PMC9620001", "PMC9620002", "PMC9620003"],
                ),
            ]
        },
    )
    exp_full = tmp_path / "exp_full"
    export_site_data([DISEASE], papers_root, views_dir, exp_full, reg=synth_reg, quests_path=q_manifest, completions_path=q_ledger)
    q_edge = json.loads((exp_full / "quests.json").read_text(encoding="utf-8"))["quests"][0]
    assert q_edge["status"] == "completed"
    assert q_edge["completed_at"] == "2025-11-06"
    assert q_edge["completed_by"] == edge_rec["completed_by"]

    # Shallow clone at goal: direct git derivation returns {}, while export fails loudly (QuestError)
    shallow_goal = tmp_path / "shallow_goal"
    _git("clone", "--depth", "1", f"file://{repo}", str(shallow_goal), cwd=tmp_path)
    assert derive_quest_completions_from_git(load_quests(q_manifest), shallow_goal / "papers", reg=synth_reg) == {}
    with pytest.raises(QuestError, match="shallow git clone"):
        export_site_data(
            [DISEASE],
            shallow_goal / "papers",
            views_dir,
            tmp_path / "exp_shallow",
            reg=synth_reg,
            quests_path=q_manifest,
            completions_path=q_ledger,
        )

    # Plain directory copy without .git at goal also fails loudly (QuestError)
    no_git_dir = tmp_path / "plain_copy"
    shutil.copytree(repo, no_git_dir, ignore=shutil.ignore_patterns(".git"))
    with pytest.raises(QuestError, match="no git repository"):
        export_site_data(
            [DISEASE],
            no_git_dir / "papers",
            views_dir,
            tmp_path / "exp_plain",
            reg=synth_reg,
            quests_path=q_manifest,
            completions_path=q_ledger,
        )

    # Persisting into the ledger protects completed_at against history rebase and refuses post-completion target edits
    freeze_res = freeze_completed_quests(
        load_quests(q_manifest),
        papers_by_id={
            "PMC9620001": {"paper_id": "PMC9620001", "title": "T1", "contributor": "fake-ann"},
            "PMC9620002": {"paper_id": "PMC9620002", "title": "T2", "contributor": "Harlan144"},
            "PMC9620003": {"paper_id": "PMC9620003", "title": "T3", "contributor": "fake_ben"},
        },
        completions_path=q_ledger,
        papers_root=papers_root,
        persist=True,
        reg=synth_reg,
    )
    assert freeze_res["frozen_now"] == ["edge-mission"]
    _git("rebase", "--root", "--force-rebase", date_iso="2026-03-01T12:00:00Z")
    exp_rebased = tmp_path / "exp_rebased"
    export_site_data(
        [DISEASE],
        papers_root,
        views_dir,
        exp_rebased,
        reg=synth_reg,
        quests_path=q_manifest,
        completions_path=q_ledger,
    )
    q_rebased = json.loads((exp_rebased / "quests.json").read_text(encoding="utf-8"))["quests"][0]
    assert q_rebased["completed_at"] == "2025-11-06"
    assert q_rebased["completed_by"] == edge_rec["completed_by"]

    _write_quest_manifest(
        q_manifest,
        {
            "quests": [
                _valid_quest(
                    slug="edge-mission",
                    title="Edge Case Mission",
                    goal_count=4,
                    pmcids=["PMC9620001", "PMC9620002", "PMC9620003", "PMC9620004"],
                ),
            ]
        },
    )
    with pytest.raises(QuestError, match="disagrees with manifest"):
        export_site_data(
            [DISEASE],
            papers_root,
            views_dir,
            tmp_path / "exp_expanded",
            reg=synth_reg,
            quests_path=q_manifest,
            completions_path=q_ledger,
        )


def test_quest_immutability_guard_blocks_ledger_manifest_and_backdating_tampering(
    tmp_path: Path, synth_reg: Registry
) -> None:
    repo = tmp_path / "guard_repo"
    papers_root = repo / "papers"
    papers_root.mkdir(parents=True)

    def _git(*args: str, date_iso: str | None = None) -> str:
        env = dict(os.environ)
        if date_iso is not None:
            env["GIT_AUTHOR_DATE"] = date_iso
            env["GIT_COMMITTER_DATE"] = date_iso
        res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=False)
        assert res.returncode == 0, res.stderr
        return res.stdout.strip()

    _git("init", "-b", "main")
    _git("config", "user.name", "Test User")
    _git("config", "user.email", "user@example.org")

    q_active = _valid_quest(slug="active-q", goal_count=2, pmcids=["PMC9700001", "PMC9700002"])
    q_next = _valid_quest(slug="next-q", goal_count=2, pmcids=["PMC9700003", "PMC9700004"])
    q_done = _valid_quest(
        slug="done-q",
        status="completed",
        completed_at="2025-11-01",
        completed_by=[{"contributor": "fake_ann", "papers": 1, "reviews": 0}],
        pmcids=["PMC9700005"],
    )
    manifest_path = repo / "src" / "a4b" / "quests.yaml"
    ledger_path = repo / "src" / "a4b" / "quest_completions.yaml"
    manifest_path.parent.mkdir(parents=True)
    _write_quest_manifest(manifest_path, {"quests": [q_active, q_next, q_done]})
    ledger_path.write_text("{}\n", encoding="utf-8")

    # Commit 1 (2025-11-02): first target for active-q
    _write_v04_entry(papers_root, "PMC9700001", contributor="fake_ann")
    _git("add", ".")
    _git("commit", "-m", "Base manifest and first target", date_iso="2025-11-02T12:00:00Z")

    # Commit 2 (2025-11-05): active-q reaches goal; commit 3 (2025-11-03, backdated child!) adds first target of next-q
    _write_v04_entry(papers_root, "PMC9700002", contributor="fake_ben")
    _git("add", ".")
    _git("commit", "-m", "Complete active-q", date_iso="2025-11-05T12:00:00Z")

    # Non-monotonic backdated child commit (2025-11-03 < 2025-11-05) completing next-q cannot pull completed_at backward
    _write_v04_entry(papers_root, "PMC9700003", contributor="fake_ann")
    _write_v04_entry(papers_root, "PMC9700004", contributor="fake_cara")
    _git("add", ".")
    _git("commit", "-m", "Backdated commit completing next-q", date_iso="2025-11-03T12:00:00Z")

    derived = derive_quest_completions_from_git([q_active, q_next, q_done], papers_root, reg=synth_reg)
    assert derived["active-q"]["completed_at"] == "2025-11-05"
    assert derived["next-q"]["completed_at"] == "2025-11-05"

    # freeze_completed_quests with papers_root refuses an explicit backdated completed_at
    backdate_ledger = tmp_path / "backdate_ledger.yaml"
    backdate_ledger.write_text("{}\n", encoding="utf-8")
    with pytest.raises(QuestError, match="cannot be backdated"):
        freeze_completed_quests(
            [q_active],
            papers_by_id={
                "PMC9700001": {"paper_id": "PMC9700001", "title": "T1", "contributor": "fake_ann"},
                "PMC9700002": {"paper_id": "PMC9700002", "title": "T2", "contributor": "fake_ben"},
            },
            completions_path=backdate_ledger,
            completed_at="2025-11-01",
            papers_root=papers_root,
            reg=synth_reg,
        )

    # Freeze active-q cleanly at base commit
    freeze_completed_quests(
        [q_active, q_next, q_done],
        papers_by_id={
            "PMC9700001": {"paper_id": "PMC9700001", "title": "T1", "contributor": "fake_ann"},
            "PMC9700002": {"paper_id": "PMC9700002", "title": "T2", "contributor": "fake_ben"},
        },
        completions_path=ledger_path,
        papers_root=papers_root,
        reg=synth_reg,
    )
    _git("add", ".")
    _git("commit", "-m", "Freeze active-q and next-q", date_iso="2025-11-06T12:00:00Z")
    base_sha = _git("rev-parse", "HEAD")

    # Valid append of a new quest + archiving done-q with identical frozen fields passes
    q_extra = _valid_quest(slug="extra-q", goal_count=1, pmcids=["PMC9700099"])
    q_done_archived = {**q_done, "status": "archived"}
    _write_quest_manifest(manifest_path, {"quests": [q_active, q_next, q_done_archived, q_extra]})
    verify_quest_immutability_against_git_ref(repo, base_sha, reg=synth_reg)

    # Restore clean manifest, then verify every tampering mode fails loudly
    base_quests = load_quests(manifest_path)
    base_ledger = load_quest_completions(ledger_path)
    verify_quest_immutability([q_active, q_next, q_done], base_quests, base_ledger, base_ledger)

    # 1. Deleting an existing ledger entry fails
    without_active = {k: v for k, v in base_ledger.items() if k != "active-q"}
    with pytest.raises(QuestError, match="append-only"):
        verify_quest_immutability([q_active, q_next, q_done], [q_active, q_next, q_done], base_ledger, without_active)

    # 2. Backdating or altering an existing ledger entry fails
    tampered_date = copy.deepcopy(base_ledger)
    tampered_date["active-q"]["completed_at"] = "2025-11-01"
    with pytest.raises(QuestError, match="immutable"):
        verify_quest_immutability([q_active, q_next, q_done], [q_active, q_next, q_done], base_ledger, tampered_date)

    tampered_wall = copy.deepcopy(base_ledger)
    tampered_wall["active-q"]["completed_by"].append({"contributor": "fake_intruder", "papers": 0, "reviews": 1})
    with pytest.raises(QuestError, match="immutable"):
        verify_quest_immutability([q_active, q_next, q_done], [q_active, q_next, q_done], base_ledger, tampered_wall)

    # 3. Reopening, removing, or modifying manifest-completed quest fails
    reopened = _valid_quest(slug="done-q", status="active", pmcids=["PMC9700005"])
    with pytest.raises(QuestError, match="cannot be reopened"):
        verify_quest_immutability([q_active, q_next, q_done], [q_active, q_next, reopened], base_ledger, base_ledger)

    altered_done = {**q_done, "completed_at": "2025-10-01"}
    with pytest.raises(QuestError, match="immutable"):
        verify_quest_immutability([q_active, q_next, q_done], [q_active, q_next, altered_done], base_ledger, base_ledger)

    with pytest.raises(QuestError, match="cannot be removed"):
        verify_quest_immutability([q_active, q_next, q_done], [q_active, q_next], base_ledger, base_ledger)

    # 4. Modifying targets or goal_count on an unfrozen quest already at goal in base git history fails
    unfrozen_done = _valid_quest(slug="git-done-q", goal_count=2, pmcids=["PMC9700001", "PMC9700002"])
    expanded_unfrozen = _valid_quest(slug="git-done-q", goal_count=3, pmcids=["PMC9700001", "PMC9700002", "PMC9700009"])
    with pytest.raises(QuestError, match="reached goal in base history"):
        verify_quest_immutability(
            [unfrozen_done],
            [expanded_unfrozen],
            {},
            {},
            base_papers_root=papers_root,
            base_rev=base_sha,
            reg=synth_reg,
        )

    # 5. Newly frozen ledger entry that is backdated, forged wall, or below goal in git history fails
    forged_rec = {
        "completed_at": "2025-11-01",
        "goal_count": 2,
        "pmcids": ["PMC9700001", "PMC9700002"],
        "completed_by": [{"contributor": "fake_ann", "papers": 1, "reviews": 0}, {"contributor": "fake_ben", "papers": 1, "reviews": 0}],
    }
    with pytest.raises(QuestError, match="backdated"):
        verify_quest_immutability(
            [unfrozen_done],
            [unfrozen_done],
            {},
            {"git-done-q": forged_rec},
            head_papers_root=papers_root,
            reg=synth_reg,
        )

    forged_wall_rec = {
        **forged_rec,
        "completed_at": "2025-11-05",
        "completed_by": [{"contributor": "fake_forger", "papers": 2, "reviews": 0}],
    }
    with pytest.raises(QuestError, match="disagrees with git goal commit wall"):
        verify_quest_immutability(
            [unfrozen_done],
            [unfrozen_done],
            {},
            {"git-done-q": forged_wall_rec},
            head_papers_root=papers_root,
            reg=synth_reg,
        )

    unmet_q = _valid_quest(slug="unmet-q", goal_count=2, pmcids=["PMC9700001", "PMC9700098"])
    with pytest.raises(QuestError, match="has not reached goal_count"):
        verify_quest_immutability(
            [unmet_q],
            [unmet_q],
            {},
            {
                "unmet-q": {
                    "completed_at": "2025-11-05",
                    "goal_count": 2,
                    "pmcids": ["PMC9700001", "PMC9700098"],
                    "completed_by": [{"contributor": "fake_ann", "papers": 1, "reviews": 0}],
                }
            },
            head_papers_root=papers_root,
            reg=synth_reg,
        )

    # Git-ref wrapper rejects tampered working-tree ledger against base_sha
    ledger_path.write_text("{}\n", encoding="utf-8")
    with pytest.raises(QuestError, match="append-only"):
        verify_quest_immutability_against_git_ref(repo, base_sha, reg=synth_reg)


def test_quest_immutability_guard_refuses_bad_base_ref_and_postdated_forged_wall(
    tmp_path: Path, synth_reg: Registry
) -> None:
    repo = tmp_path / "ref_and_postdate_repo"
    papers_root = repo / "papers"
    papers_root.mkdir(parents=True)
    (repo / "schema").symlink_to(REPO_ROOT / "schema")

    def _git(*args: str, date_iso: str | None = None) -> str:
        env = dict(os.environ)
        if date_iso is not None:
            env["GIT_AUTHOR_DATE"] = date_iso
            env["GIT_COMMITTER_DATE"] = date_iso
        res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=False)
        assert res.returncode == 0, res.stderr
        return res.stdout.strip()

    _git("init", "-b", "main")
    _git("config", "user.name", "Test User")
    _git("config", "user.email", "user@example.org")

    # Initial valid commit before quests.yaml or quest_completions.yaml existed
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _git("add", "README.md")
    _git("commit", "-m", "Empty base", date_iso="2025-11-01T12:00:00Z")
    empty_base_sha = _git("rev-parse", "HEAD")

    q_target = _valid_quest(slug="git-q", goal_count=2, pmcids=["PMC9710001", "PMC9710002"])
    manifest_path = repo / "src" / "a4b" / "quests.yaml"
    ledger_path = repo / "src" / "a4b" / "quest_completions.yaml"
    manifest_path.parent.mkdir(parents=True)
    _write_quest_manifest(manifest_path, {"quests": [q_target]})
    ledger_path.write_text("{}\n", encoding="utf-8")
    _write_v04_entry(papers_root, "PMC9710001", contributor="fake_ann")
    _write_v04_entry(papers_root, "PMC9710002", contributor="fake_ben")
    _git("add", ".")
    _git("commit", "-m", "Add quest and reaching papers", date_iso="2025-11-05T12:00:00Z")
    goal_sha = _git("rev-parse", "HEAD")

    # Legitimate absent quest files at a valid earlier commit still pass
    verify_quest_immutability_against_git_ref(repo, empty_base_sha, reg=synth_reg)

    # Missing, invalid, non-commit, or zero-OID base_ref fails loudly
    for bad_ref in ("", "0" * 40, "origin/nonexistent-branch", f"{goal_sha}^{{tree}}"):
        with pytest.raises(QuestError):
            verify_quest_immutability_against_git_ref(repo, bad_ref, reg=synth_reg)
        with pytest.raises(QuestError):
            derive_quest_completions_from_git([q_target], papers_root, reg=synth_reg, rev=bad_ref)

    # Post-dated (+1 day) ledger entry with forged completed_by wall must be refused
    ledger_path.write_text(
        yaml.safe_dump(
            {
                "git-q": {
                    "completed_at": "2025-11-06",
                    "goal_count": 2,
                    "pmcids": ["PMC9710001", "PMC9710002"],
                    "completed_by": [{"contributor": "fake_forger", "papers": 2, "reviews": 0}],
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    with pytest.raises(QuestError, match="disagrees with git goal commit wall"):
        verify_quest_immutability_against_git_ref(repo, goal_sha, reg=synth_reg)

    # Post-dated (+1 day) manifest completion fields with forged completed_by wall must also be refused
    ledger_path.write_text("{}\n", encoding="utf-8")
    _write_quest_manifest(
        manifest_path,
        {
            "quests": [
                _valid_quest(
                    slug="git-q",
                    goal_count=2,
                    status="completed",
                    completed_at="2025-11-06",
                    completed_by=[{"contributor": "fake_forger", "papers": 2, "reviews": 0}],
                    pmcids=["PMC9710001", "PMC9710002"],
                )
            ]
        },
    )
    with pytest.raises(QuestError, match="disagrees with git goal commit wall"):
        verify_quest_immutability_against_git_ref(repo, goal_sha, reg=synth_reg)


def test_git_replay_cache_keys_symlinks_deletions_multifolder_and_equivalence(
    tmp_path: Path, views_dir: Path, synth_reg: Registry
) -> None:
    repo = tmp_path / "replay_repo"
    papers_root = repo / "papers"
    papers_root.mkdir(parents=True)

    def _git(*args: str, date_iso: str | None = None) -> None:
        env = dict(os.environ)
        if date_iso is not None:
            env["GIT_AUTHOR_DATE"] = date_iso
            env["GIT_COMMITTER_DATE"] = date_iso
        res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=False)
        assert res.returncode == 0, res.stderr

    _git("init", "-b", "main")
    _git("config", "user.name", "Test User")
    _git("config", "user.email", "user@example.org")

    q_list = [
        # Shared target PMC9800001 across q-first and q-second; q-first finishes first, q-second picks up later edits
        _valid_quest(slug="q-first", goal_count=2, pmcids=["PMC9800001", "PMC9800002"]),
        _valid_quest(slug="q-second", goal_count=2, pmcids=["PMC9800001", "PMC9800003"]),
        # Tests entry_cache isolation (pmcid/links/experiments/claims/paper), review_cache isolation, pre-goal delete, symlink
        _valid_quest(slug="q-cache", goal_count=2, pmcids=["PMC9800004", "PMC9800005"]),
        # Tests multi-folder fallback for same PMCID + v0.2 in-memory upgrade without mutating yaml_cache
        _valid_quest(slug="q-multi", goal_count=1, pmcids=["PMC9800006"]),
    ]

    # Commit 1 (2025-11-01):
    # - PMC9800001 valid
    # - PMC9800004 valid, plus PMC9800005 copying PMC9800004 blobs verbatim (same paper_id: PMC9800004 -> MUST NOT hit entry_cache!)
    # - PMC9800004 has valid review fake-r1.yaml AND PMC9800005 copies that exact review blob verbatim (paper_id mismatch!)
    e1 = _write_v04_entry(papers_root, "PMC9800001", contributor="fake_ann")
    e4 = _write_v04_entry(papers_root, "PMC9800004", contributor="fake_ann")
    r4 = _write_valid_review(e4, "fake-r1", 7201)
    e5 = papers_root / "PMC9800" / "PMC9800005"
    e5.mkdir(parents=True)
    for fname in ("paper.yaml", "experiments.yaml", "claims.yaml"):
        (e5 / fname).write_bytes((e4 / fname).read_bytes())
    (e5 / "reviews").mkdir()
    (e5 / "reviews" / "fake-r1.yaml").write_bytes(r4.read_bytes())
    # Multi-folder v0.2 for PMC9800006: a/PMC9800006 (fake_first) and b/PMC9800006 (fake_second)
    e6_a = write_paper_entry(
        papers_root / "a",
        "PMC9800006",
        schema_version="0.2",
        contributor="fake_first",
        disease_id=DISEASE,
        disease_label="synthetic fixture condition A",
        sharded=False,
    )
    write_paper_entry(
        papers_root / "b",
        "PMC9800006",
        schema_version="0.2",
        contributor="fake_second",
        disease_id=DISEASE,
        disease_label="synthetic fixture condition A",
        sharded=False,
    )
    _git("add", ".")
    _git("commit", "-m", "Commit 1", date_iso="2025-11-01T12:00:00Z")

    # Commit 2 (2025-11-02):
    # - PMC9800002 completes q-first
    # - Delete PMC9800004 BEFORE q-cache completes, and delete a/PMC9800006 (q-multi already froze at commit 1)
    # - Add symlink review in PMC9800001/reviews/sym-rev.yaml (must be ignored)
    # - Fix e5 paper.yaml to PMC9800005, then break e5 with invalid links.yaml
    _write_v04_entry(papers_root, "PMC9800002", contributor="fake_ben")
    shutil.rmtree(e4)
    shutil.rmtree(e6_a)
    (e1 / "reviews").mkdir(exist_ok=True)
    (e1 / "reviews" / "sym-rev.yaml").symlink_to(e1 / "paper.yaml")
    shutil.rmtree(e5)
    e5 = _write_v04_entry(papers_root, "PMC9800005", contributor="fake_cara")
    (e5 / "links.yaml").write_text("schema_version: '0.4'\npaper_id: PMC9800005\nlinks: not-a-list\n", encoding="utf-8")
    _git("add", "-A")
    _git("commit", "-m", "Commit 2", date_iso="2025-11-02T12:00:00Z")

    # Commit 3 (2025-11-03):
    # - Even after q-first completed, PMC9800001 stays tracked for q-second! Add review on PMC9800001 and add PMC9800003
    # - Fix e5 links.yaml (remove broken links) while breaking e5 experiments.yaml & claims.yaml (same paper_oid!)
    # - Re-add e4 with symlinked claims.yaml (must NOT complete q-cache!)
    _write_valid_review(e1, "fake-r2", 7202)
    _write_v04_entry(papers_root, "PMC9800003", contributor="fake_dan")
    (e5 / "links.yaml").unlink()
    e5_orig_exp = (e5 / "experiments.yaml").read_bytes()
    e5_orig_claims = (e5 / "claims.yaml").read_bytes()
    (e5 / "experiments.yaml").write_text("schema_version: '0.4'\npaper_id: PMC9800005\nexperiments: []\n", encoding="utf-8")
    (e5 / "claims.yaml").write_text("schema_version: '0.4'\npaper_id: PMC9800005\nclaims: []\n", encoding="utf-8")
    e4 = _write_v04_entry(papers_root, "PMC9800004", contributor="fake_ann")
    (e4 / "claims.yaml").unlink()
    (e4 / "claims.yaml").symlink_to(e4 / "paper.yaml")
    _git("add", "-A")
    _git("commit", "-m", "Commit 3", date_iso="2025-11-03T12:00:00Z")

    # Commit 4 (2025-11-04):
    # - Restore e5 experiments.yaml & claims.yaml (same paper_oid as Commit 2/3 -> tests experiments_oid/claims_oid keys)
    # - Replace e4 symlink claims.yaml with real claims.yaml (unlink symlink first so write doesn't follow it!),
    #   add invalid review (missing verdicts) on e4, and update e4 paper.yaml contributor to fake_eva;
    #   also move valid review on e5 to wrong filename
    (e5 / "experiments.yaml").write_bytes(e5_orig_exp)
    (e5 / "claims.yaml").write_bytes(e5_orig_claims)
    (e4 / "claims.yaml").unlink()
    _write_v04_entry(papers_root, "PMC9800004", contributor="fake_eva")
    (e4 / "reviews").mkdir(exist_ok=True)
    (e4 / "reviews" / "fake-r3.yaml").write_text("schema_version: review-0.1\npaper_id: PMC9800004\n", encoding="utf-8")
    r5_good = _write_valid_review(e5, "fake-r4", 7204)
    (e5 / "reviews" / "wrong-name.yaml").write_bytes(r5_good.read_bytes())
    r5_good.unlink()
    _git("add", "-A")
    _git("commit", "-m", "Commit 4", date_iso="2025-11-04T12:00:00Z")

    # Commit 5 (2025-11-05): fix fake-r3.yaml on e4 (now valid, new rev_oid) AFTER goal already reached at Commit 4
    _write_valid_review(e4, "fake-r3", 7205)
    _git("add", "-A")
    _git("commit", "-m", "Commit 5", date_iso="2025-11-05T12:00:00Z")

    derived = derive_quest_completions_from_git(q_list, papers_root, reg=synth_reg)
    assert derived["q-multi"]["completed_at"] == "2025-11-01"
    assert derived["q-multi"]["completed_by"] == [{"contributor": "fake_first", "papers": 1, "reviews": 0}]

    assert derived["q-first"]["completed_at"] == "2025-11-02"
    assert derived["q-first"]["completed_by"] == [
        {"contributor": "fake_ann", "papers": 1, "reviews": 0},
        {"contributor": "fake_ben", "papers": 1, "reviews": 0},
    ]

    assert derived["q-second"]["completed_at"] == "2025-11-03"
    assert derived["q-second"]["completed_by"] == [
        {"contributor": "fake_ann", "papers": 1, "reviews": 0},
        {"contributor": "fake_dan", "papers": 1, "reviews": 0},
        {"contributor": "fake-r2", "papers": 0, "reviews": 1},
    ]

    assert derived["q-cache"]["completed_at"] == "2025-11-04"
    # wrong-name.yaml ignored despite matching rev_oid; broken fake-r3 ignored; fake_eva replaces fake_ann
    assert derived["q-cache"]["completed_by"] == [
        {"contributor": "fake_cara", "papers": 1, "reviews": 0},
        {"contributor": "fake_eva", "papers": 1, "reviews": 0},
    ]

    # Replay equivalence: checking out Commit 4 cleanly and running live export_site_data matches derived["q-cache"]
    _git("checkout", "-q", "HEAD~1")
    live_out = tmp_path / "live_c4"
    q_manifest_c4 = _write_quest_manifest(tmp_path / "q_c4.yaml", {"quests": [q_list[2]]})
    q_ledger_empty = tmp_path / "empty_ledger.yaml"
    q_ledger_empty.write_text("{}\n", encoding="utf-8")
    export_site_data(
        [DISEASE],
        papers_root,
        views_dir,
        live_out,
        reg=synth_reg,
        quests_path=q_manifest_c4,
        completions_path=q_ledger_empty,
    )
    live_q = json.loads((live_out / "quests.json").read_text(encoding="utf-8"))["quests"][0]
    assert live_q["completed_by"] == derived["q-cache"]["completed_by"]
    assert live_q["completed_at"] == derived["q-cache"]["completed_at"]
    _git("checkout", "-q", "main")


def test_export_cache_dir_reflects_manifest_ledger_changes_and_fails_closed_on_poisoned_cache(
    tmp_path: Path, views_dir: Path, synth_reg: Registry
) -> None:
    repo = tmp_path / "cache_repo"
    papers_root = repo / "papers"
    e1 = _write_v04_entry(papers_root, "PMC9810001", contributor="fake_ann")
    _write_v04_entry(papers_root, "PMC9810002", contributor="fake_ben")
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "user@example.org"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "Add cache test papers"],
        env={**os.environ, "GIT_AUTHOR_DATE": "2025-11-10T12:00:00Z", "GIT_COMMITTER_DATE": "2025-11-10T12:00:00Z"},
        check=True,
    )

    q_manifest = _write_quest_manifest(
        tmp_path / "quests.yaml",
        {"quests": [_valid_quest(slug="cache-q", goal_count=3, pmcids=["PMC9810001", "PMC9810002", "PMC9810003"])]},
    )
    q_ledger = tmp_path / "quest_completions.yaml"
    q_ledger.write_text("{}\n", encoding="utf-8")
    cache_dir = tmp_path / "entry_cache"

    # Cold export with cache_dir (2/3 active)
    out1 = tmp_path / "out1"
    export_site_data(
        [DISEASE], papers_root, views_dir, out1, reg=synth_reg, cache_dir=cache_dir,
        quests_path=q_manifest, completions_path=q_ledger,
    )
    q1 = json.loads((out1 / "quests.json").read_text(encoding="utf-8"))["quests"][0]
    assert q1["status"] == "active"
    assert q1["completed"] == 2

    # Warm export after manifest + ledger update MUST NOT return stale cached quest status
    _write_quest_manifest(
        q_manifest,
        {
            "quests": [
                _valid_quest(slug="cache-q", goal_count=2, pmcids=["PMC9810001", "PMC9810002"]),
                _valid_quest(slug="cache-q2", goal_count=2, pmcids=["PMC9810001", "PMC9810003"]),
            ]
        },
    )
    freeze_completed_quests(
        [_valid_quest(slug="cache-q", goal_count=2, pmcids=["PMC9810001", "PMC9810002"])],
        papers_by_id={
            "PMC9810001": {"paper_id": "PMC9810001", "title": "T1", "contributor": "fake_ann"},
            "PMC9810002": {"paper_id": "PMC9810002", "title": "T2", "contributor": "fake_ben"},
        },
        completions_path=q_ledger,
        completed_at="2025-11-20",
    )
    out2 = tmp_path / "out2"
    export_site_data(
        [DISEASE], papers_root, views_dir, out2, reg=synth_reg, cache_dir=cache_dir,
        quests_path=q_manifest, completions_path=q_ledger,
    )
    by_slug = {q["slug"]: q for q in json.loads((out2 / "quests.json").read_text(encoding="utf-8"))["quests"]}
    assert by_slug["cache-q"]["status"] == "completed"
    assert by_slug["cache-q"]["completed_at"] == "2025-11-20"
    assert by_slug["cache-q2"]["status"] == "active"
    assert by_slug["cache-q2"]["completed"] == 1

    # Poison cache receipts AND corrupt an entry on disk -> export must fail closed (exclude invalid entry)
    for receipt in cache_dir.rglob("*.json"):
        payload = json.loads(receipt.read_text(encoding="utf-8"))
        payload["kind"] = "v01"
        receipt.write_text(json.dumps(payload), encoding="utf-8")
    claims_doc = yaml.safe_load((e1 / "claims.yaml").read_text(encoding="utf-8"))
    claims_doc["claims"][0]["predicate"] = "not_a_real_predicate"
    (e1 / "claims.yaml").write_text(yaml.safe_dump(claims_doc, sort_keys=False), encoding="utf-8")

    out3 = tmp_path / "out3"
    export_site_data(
        [DISEASE], papers_root, views_dir, out3, reg=synth_reg, cache_dir=cache_dir,
        quests_path=q_manifest, completions_path=q_ledger,
    )
    by_slug3 = {q["slug"]: q for q in json.loads((out3 / "quests.json").read_text(encoding="utf-8"))["quests"]}
    assert by_slug3["cache-q2"]["completed"] == 0
    assert by_slug3["cache-q2"]["targets"][0]["status"] == "open"


def test_completed_at_canonical_dates_utc_offsets_and_base_history_immutability(
    tmp_path: Path, synth_reg: Registry
) -> None:
    repo = tmp_path / "canonical_dates_repo"
    papers_root = repo / "papers"
    papers_root.mkdir(parents=True)
    (repo / "schema").symlink_to(REPO_ROOT / "schema")

    def _git(*args: str, date_iso: str | None = None) -> str:
        env = dict(os.environ)
        if date_iso is not None:
            env["GIT_AUTHOR_DATE"] = date_iso
            env["GIT_COMMITTER_DATE"] = date_iso
        res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=False)
        assert res.returncode == 0, res.stderr
        return res.stdout.strip()

    _git("init", "-b", "main")
    _git("config", "user.name", "Test User")
    _git("config", "user.email", "user@example.org")

    q_at_goal = _valid_quest(slug="goal-q", goal_count=1, pmcids=["PMC9720001", "PMC9720002"])
    q_below = _valid_quest(slug="below-q", goal_count=2, pmcids=["PMC9720003", "PMC9720004"])
    manifest_path = repo / "src" / "a4b" / "quests.yaml"
    ledger_path = repo / "src" / "a4b" / "quest_completions.yaml"
    manifest_path.parent.mkdir(parents=True)
    _write_quest_manifest(manifest_path, {"quests": [q_at_goal, q_below]})
    ledger_path.write_text("{}\n", encoding="utf-8")

    e1 = _write_v04_entry(papers_root, "PMC9720001", contributor="fake_ann")
    _write_v04_entry(papers_root, "PMC9720003", contributor="fake_ben")
    _git("add", ".")
    _git("commit", "-m", "Base commit with goal-q reached and below-q at 1/2", date_iso="2025-11-05T12:00:00Z")
    base_sha = _git("rev-parse", "HEAD")

    # Later commits add a late review on goal-q and complete below-q on HEAD
    _write_valid_review(e1, "fake-late", 7301)
    _write_v04_entry(papers_root, "PMC9720004", contributor="fake_cara")
    _git("add", ".")
    _git("commit", "-m", "Post-goal review and below-q completion", date_iso="2025-11-08T12:00:00Z")

    # Non-canonical ISO dates (ISO week, ordinal, basic format, unpadded, bad calendar) must fail loudly
    for bad_date in (
        "2025-W01-1",
        "2025-W01-1T00:00:00",
        "2025-001",
        "20250101",
        "20250101T000000",
        "2025-1-5",
        "2025-02-30",
    ):
        bad_ledger = tmp_path / "bad_date_ledger.yaml"
        bad_ledger.write_text(
            yaml.safe_dump(
                {
                    "goal-q": {
                        "completed_at": bad_date,
                        "goal_count": 1,
                        "pmcids": ["PMC9720001", "PMC9720002"],
                        "completed_by": [{"contributor": "fake_ann", "papers": 1, "reviews": 0}],
                    }
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        with pytest.raises(QuestError, match="valid ISO date"):
            load_quest_completions(bad_ledger)

        bad_man = tmp_path / "bad_date_manifest.yaml"
        _write_quest_manifest(
            bad_man,
            {
                "quests": [
                    _valid_quest(
                        slug="goal-q",
                        status="completed",
                        completed_at=bad_date,
                        completed_by=[{"contributor": "fake_ann", "papers": 1, "reviews": 0}],
                        goal_count=1,
                        pmcids=["PMC9720001", "PMC9720002"],
                    )
                ]
            },
        )
        with pytest.raises(QuestError, match="valid ISO date"):
            load_quests(bad_man)

        unused_ledger = tmp_path / "unused_ledger.yaml"
        unused_ledger.write_text("{}\n", encoding="utf-8")
        with pytest.raises(QuestError, match="valid ISO date"):
            freeze_completed_quests(
                [q_at_goal],
                papers_by_id={"PMC9720001": {"paper_id": "PMC9720001", "title": "T1", "contributor": "fake_ann"}},
                completions_path=unused_ledger,
                completed_at=bad_date,
                papers_root=papers_root,
                reg=synth_reg,
            )

    # UTC offset normalization: 2025-11-05T00:00:00+14:00 is 2025-11-04 UTC -> backdated before 2025-11-05
    tz_backdated = "2025-11-05T00:00:00+14:00"
    with pytest.raises(QuestError, match="backdated"):
        verify_quest_immutability(
            [q_at_goal],
            [q_at_goal],
            {},
            {
                "goal-q": {
                    "completed_at": tz_backdated,
                    "goal_count": 1,
                    "pmcids": ["PMC9720001", "PMC9720002"],
                    "completed_by": [{"contributor": "fake_ann", "papers": 1, "reviews": 0}],
                }
            },
            head_papers_root=papers_root,
            reg=synth_reg,
        )
    with pytest.raises(QuestError, match="backdated"):
        verify_quest_immutability(
            [q_at_goal],
            [
                _valid_quest(
                    slug="goal-q",
                    status="completed",
                    completed_at=tz_backdated,
                    completed_by=[{"contributor": "fake_ann", "papers": 1, "reviews": 0}],
                    goal_count=1,
                    pmcids=["PMC9720001", "PMC9720002"],
                )
            ],
            {},
            {},
            head_papers_root=papers_root,
            reg=synth_reg,
        )
    tz_freeze_ledger = tmp_path / "tz_freeze_ledger.yaml"
    tz_freeze_ledger.write_text("{}\n", encoding="utf-8")
    with pytest.raises(QuestError, match="cannot be backdated"):
        freeze_completed_quests(
            [q_at_goal],
            papers_by_id={"PMC9720001": {"paper_id": "PMC9720001", "title": "T1", "contributor": "fake_ann"}},
            completions_path=tz_freeze_ledger,
            completed_at=tz_backdated,
            papers_root=papers_root,
            reg=synth_reg,
        )

    # Post-dated freeze_completed_quests(..., completed_at=...) retains git goal-commit wall (not post-goal review)
    freeze_completed_quests(
        [q_at_goal],
        papers_by_id={"PMC9720001": {"paper_id": "PMC9720001", "title": "T1", "contributor": "fake_ann"}},
        completions_path=ledger_path,
        completed_at="2025-11-10",
        papers_root=papers_root,
        reg=synth_reg,
    )
    frozen_entry = load_quest_completions(ledger_path)["goal-q"]
    assert frozen_entry["completed_at"] == "2025-11-10"
    assert frozen_entry["completed_by"] == [{"contributor": "fake_ann", "papers": 1, "reviews": 0}]
    verify_quest_immutability_against_git_ref(repo, base_sha, reg=synth_reg)

    # Reset ledger, then test base-history immutability rules independently:
    ledger_path.write_text("{}\n", encoding="utf-8")

    # 1. Modifying pmcids ONLY (same goal_count) on an unfrozen base-at-goal quest fails
    with pytest.raises(QuestError, match="cannot modify targets or goal_count"):
        verify_quest_immutability(
            [q_at_goal],
            [_valid_quest(slug="goal-q", goal_count=1, pmcids=["PMC9720001", "PMC9720099"])],
            {},
            {},
            base_papers_root=papers_root,
            base_rev=base_sha,
            reg=synth_reg,
        )

    # 2. Modifying goal_count ONLY (same pmcids) on an unfrozen base-at-goal quest fails
    with pytest.raises(QuestError, match="cannot modify targets or goal_count"):
        verify_quest_immutability(
            [q_at_goal],
            [_valid_quest(slug="goal-q", goal_count=2, pmcids=["PMC9720001", "PMC9720002"])],
            {},
            {},
            base_papers_root=papers_root,
            base_rev=base_sha,
            reg=synth_reg,
        )

    # 3. Removing an unfrozen base-at-goal quest fails
    with pytest.raises(QuestError, match="cannot be removed from manifest"):
        verify_quest_immutability(
            [q_at_goal],
            [],
            {},
            {},
            base_papers_root=papers_root,
            base_rev=base_sha,
            reg=synth_reg,
        )

    # 4. Archiving an unfrozen base-at-goal quest without freezing it fails, while freezing then archiving passes
    with pytest.raises(QuestError, match="freeze completion before archiving"):
        verify_quest_immutability(
            [q_at_goal],
            [_valid_quest(slug="goal-q", status="archived", goal_count=1, pmcids=["PMC9720001", "PMC9720002"])],
            {},
            {},
            base_papers_root=papers_root,
            base_rev=base_sha,
            reg=synth_reg,
        )
    verify_quest_immutability(
        [q_at_goal],
        [_valid_quest(slug="goal-q", status="archived", goal_count=1, pmcids=["PMC9720001", "PMC9720002"])],
        {},
        {"goal-q": frozen_entry},
        base_papers_root=papers_root,
        head_papers_root=papers_root,
        base_rev=base_sha,
        reg=synth_reg,
    )

    # 5. A quest below goal at base_sha (even if it reaches goal on HEAD) CAN still be edited against base_sha
    _write_quest_manifest(
        manifest_path,
        {
            "quests": [
                q_at_goal,
                _valid_quest(slug="below-q", goal_count=3, pmcids=["PMC9720003", "PMC9720004", "PMC9720005"]),
            ]
        },
    )
    verify_quest_immutability_against_git_ref(repo, base_sha, reg=synth_reg)

    # 6. Leading-dash git revisions are rejected upfront (even on shallow clones)
    with pytest.raises(QuestError, match="invalid git revision"):
        derive_quest_completions_from_git([q_at_goal], papers_root, reg=synth_reg, rev="--all")
    shallow = tmp_path / "shallow_dash"
    _git("clone", "--depth", "1", f"file://{repo}", str(shallow))
    with pytest.raises(QuestError, match="invalid git revision"):
        derive_quest_completions_from_git([q_at_goal], shallow / "papers", reg=synth_reg, rev="--all")


def test_git_replay_cache_isolation_symlinks_deletions_and_v02_immutability(
    tmp_path: Path, synth_reg: Registry
) -> None:
    repo = tmp_path / "cache_isolation_repo"
    papers_root = repo / "papers"
    papers_root.mkdir(parents=True)

    def _git(*args: str, date_iso: str | None = None) -> None:
        env = dict(os.environ)
        if date_iso is not None:
            env["GIT_AUTHOR_DATE"] = date_iso
            env["GIT_COMMITTER_DATE"] = date_iso
        res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=False)
        assert res.returncode == 0, res.stderr

    _git("init", "-b", "main")
    _git("config", "user.name", "Test User")
    _git("config", "user.email", "user@example.org")

    q_list = [
        _valid_quest(slug="q-c01", goal_count=1, pmcids=["PMC9820002"]),
        _valid_quest(slug="q-c03", goal_count=1, pmcids=["PMC9820003"]),
        _valid_quest(slug="q-c04", goal_count=1, pmcids=["PMC9820004"]),
        _valid_quest(slug="q-c06", goal_count=2, pmcids=["PMC9820001", "PMC9820005"]),
        _valid_quest(slug="q-c07", goal_count=1, pmcids=["PMC9820006"]),
        _valid_quest(slug="q-c09", goal_count=1, pmcids=["PMC9820007"]),
        _valid_quest(slug="q-c10", goal_count=1, pmcids=["PMC9820008"]),
        _valid_quest(slug="q-c11", goal_count=1, pmcids=["PMC9820009"]),
        _valid_quest(slug="q-c12", goal_count=2, pmcids=["PMC9820010", "PMC9820011"]),
        _valid_quest(slug="q-c14", goal_count=1, pmcids=["PMC9820012"]),
    ]

    # Commit 1:
    # - PMC9820001 valid with wrong-name review (fake-r6) and valid review (fake-r7)
    # - PMC9820003 valid paper/exp, broken claims; PMC9820004 valid paper/claims, broken exp
    # - PMC9820007 valid entry EXCEPT symlinked links.yaml pointing to valid flow YAML
    # - PMC9820008 valid entry with symlinked review pointing to valid flow YAML
    # - PMC9820009 in two folders: a/ invalid, b/ valid (fake_second)
    # - PMC9820010 valid (will be deleted in Commit 2)
    # - PMC9820012 v0.2 valid paper/exp, broken v0.2 claims (triggers upgrade_v02_to_v03 before validation fails)
    e1 = _write_v04_entry(papers_root, "PMC9820001", contributor="fake_ann")
    r6 = _write_valid_review(e1, "fake-r6", 7401)
    wrong_r6 = e1 / "reviews" / "wrong-name.yaml"
    wrong_r6.write_bytes(r6.read_bytes())
    r6.unlink()
    r7 = _write_valid_review(e1, "fake-r7", 7402)

    e3 = _write_v04_entry(papers_root, "PMC9820003", contributor="fake_c3")
    e3_orig_claims = (e3 / "claims.yaml").read_bytes()
    (e3 / "claims.yaml").write_text("schema_version: '0.4'\npaper_id: PMC9820003\nclaims: []\n", encoding="utf-8")

    e4 = _write_v04_entry(papers_root, "PMC9820004", contributor="fake_c4")
    e4_orig_exp = (e4 / "experiments.yaml").read_bytes()
    (e4 / "experiments.yaml").write_text("schema_version: '0.4'\npaper_id: PMC9820004\nexperiments: []\n", encoding="utf-8")

    e7 = _write_v04_entry(papers_root, "PMC9820007", contributor="fake_c7")
    (e7 / "links.yaml").symlink_to('{schema_version: "0.4", paper_id: PMC9820007, links: []}')

    e8 = _write_v04_entry(papers_root, "PMC9820008", contributor="fake_c8")
    (e8 / "reviews").mkdir(exist_ok=True)
    (e8 / "reviews" / "sym-r10.yaml").symlink_to("{paper_id: PMC9820008, verdicts: [], provenance: {reviewer: sym-r10}}")

    e9_a = _write_v04_entry(papers_root / "a", "PMC9820009", contributor="fake_first")
    (e9_a / "claims.yaml").write_text("schema_version: '0.4'\npaper_id: PMC9820009\nclaims: []\n", encoding="utf-8")
    _write_v04_entry(papers_root / "b", "PMC9820009", contributor="fake_second")

    e10 = _write_v04_entry(papers_root, "PMC9820010", contributor="fake_c10")

    e12 = write_paper_entry(
        papers_root,
        "PMC9820012",
        schema_version="0.2",
        contributor="fake_c12",
        disease_id=DISEASE,
        disease_label="synthetic fixture condition A",
    )
    e12_orig_claims = (e12 / "claims.yaml").read_bytes()
    (e12 / "claims.yaml").write_text("schema_version: '0.2'\npaper_id: PMC9820012\nclaims: []\n", encoding="utf-8")

    _git("add", "-A")
    _git("commit", "-m", "Commit 1", date_iso="2025-11-01T12:00:00Z")

    # Commit 2:
    # - PMC9820002 copies PMC9820001 blobs verbatim (same paper_id: PMC9820001 -> must NOT hit entry_cache!)
    # - Fix e3 claims.yaml ONLY, fix e4 experiments.yaml ONLY, fix e12 claims.yaml ONLY
    # - Rename wrong-name.yaml -> fake-r6.yaml (same rev_oid) and add PMC9820005 to complete q-c06
    # - PMC9820006 valid entry with copied fake-r7.yaml from PMC9820001 (wrong paper_id, same rev_name & rev_oid)
    # - Delete PMC9820010 (must pop from entered_by_pmcid before Commit 3 adds PMC9820011)
    e2 = papers_root / "PMC98200" / "PMC9820002"
    e2.mkdir(parents=True)
    for fname in ("paper.yaml", "experiments.yaml", "claims.yaml"):
        (e2 / fname).write_bytes((e1 / fname).read_bytes())

    (e3 / "claims.yaml").write_bytes(e3_orig_claims)
    (e4 / "experiments.yaml").write_bytes(e4_orig_exp)
    (e12 / "claims.yaml").write_bytes(e12_orig_claims)

    (e1 / "reviews" / "fake-r6.yaml").write_bytes(wrong_r6.read_bytes())
    wrong_r6.unlink()
    _write_v04_entry(papers_root, "PMC9820005", contributor="fake_c5")

    e6 = _write_v04_entry(papers_root, "PMC9820006", contributor="fake_c6")
    (e6 / "reviews").mkdir(exist_ok=True)
    (e6 / "reviews" / "fake-r7.yaml").write_bytes(r7.read_bytes())

    shutil.rmtree(e10)

    _git("add", "-A")
    _git("commit", "-m", "Commit 2", date_iso="2025-11-02T12:00:00Z")

    # Commit 3: add PMC9820011 (q-c12 stays incomplete because PMC9820010 was deleted in Commit 2)
    _write_v04_entry(papers_root, "PMC9820011", contributor="fake_c11")
    _git("add", "-A")
    _git("commit", "-m", "Commit 3", date_iso="2025-11-03T12:00:00Z")

    derived = derive_quest_completions_from_git(q_list, papers_root, reg=synth_reg)
    assert "q-c01" not in derived
    assert "q-c09" not in derived
    assert "q-c12" not in derived

    assert derived["q-c03"]["completed_at"] == "2025-11-02"
    assert derived["q-c04"]["completed_at"] == "2025-11-02"
    assert derived["q-c06"]["completed_by"] == [
        {"contributor": "fake_ann", "papers": 1, "reviews": 0},
        {"contributor": "fake_c5", "papers": 1, "reviews": 0},
        {"contributor": "fake-r6", "papers": 0, "reviews": 1},
        {"contributor": "fake-r7", "papers": 0, "reviews": 1},
    ]
    assert derived["q-c07"]["completed_by"] == [{"contributor": "fake_c6", "papers": 1, "reviews": 0}]
    assert derived["q-c10"]["completed_by"] == [{"contributor": "fake_c8", "papers": 1, "reviews": 0}]
    assert derived["q-c11"]["completed_by"] == [{"contributor": "fake_second", "papers": 1, "reviews": 0}]
    assert derived["q-c14"]["completed_at"] == "2025-11-02"
    assert derived["q-c14"]["completed_by"] == [{"contributor": "fake_c12", "papers": 1, "reviews": 0}]
