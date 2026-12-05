"""KAN-205: resilient site export (exclude, count, name, write exclusions.csv, warn stderr, notice on Papers/Map)
and CI full-corpus check job across stored entries under papers/."""

from __future__ import annotations

import copy
import csv
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

from jsonschema import Draft202012Validator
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

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
V01_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.1" / "papers" / "PMC1072" / "PMC10724693"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
SITE_SCHEMA = REPO_ROOT / "src" / "a4b" / "site_export.schema.json"
DISEASE = "MONDO:0001734"
HUMAN = "NCBITaxon:9606"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return Registry.load(REPO_ROOT)


@pytest.fixture(scope="module")
def views(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("kan205_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=["open_core", "share_alike"])
    return out / "views"


def _write_v02_entry(
    papers_root: Path,
    paper_id: str,
    *,
    contributor: str = "fake_alice",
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
        "title": f"FAKE study for {paper_id}",
        "year": 2026,
        "journal": "FAKE Journal",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {"contributor": contributor, "agent": "fake-agent", "model": "fake-model"},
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
            "disease_state": {"kind": "disease", "id": DISEASE, "label": "lymphangioleiomyomatosis"},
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
            "subject": {"kind": "rna", "label": f"FAKE_GENE_{i + 1}"},
            "predicate": "differs_between",
            "object": {"kind": "disease", "id": DISEASE, "label": "lymphangioleiomyomatosis"},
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
    (dest / "claims.yaml").write_text(
        yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False),
        encoding="utf-8",
    )
    return dest


def _site_index_validator() -> Draft202012Validator:
    raw = json.loads(SITE_SCHEMA.read_text(encoding="utf-8"))
    sub = {"$schema": "https://json-schema.org/draft/2020-12/schema", "$defs": raw["$defs"], "$ref": "#/$defs/siteIndex"}
    Draft202012Validator.check_schema(sub)
    return Draft202012Validator(sub)


def test_clean_corpus_emits_zero_exclusions_and_no_site_notice(
    tmp_path: Path, views: Path, reg: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_v02_entry(papers_root, "PMC0000801", contributor="fake_alice")
    assert validate_entry(e1, reg=reg) == []
    capsys.readouterr()

    exp_dir = tmp_path / "export"
    summary = export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    err = capsys.readouterr().err

    assert err == ""
    assert summary["excluded_entries"] == []
    assert summary["counts"] == {"excluded_entries": 0, "legacy_entries_excluded": 0}
    assert summary["exclusions_file"] == "exclusions.csv"

    idx = json.loads((exp_dir / "index.json").read_text(encoding="utf-8"))
    assert list(_site_index_validator().iter_errors(idx)) == []
    assert idx["excluded_entries"] == []
    assert idx["counts"] == {"excluded_entries": 0, "legacy_entries_excluded": 0}
    assert idx["exclusions_file"] == "exclusions.csv"

    with open(exp_dir / "exclusions.csv", newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
        assert rows == []
        fh.seek(0)
        assert fh.read().splitlines() == ["paper_id,folder,stage,reason"]

    site_dir = tmp_path / "dist"
    build_summary = web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT)
    assert build_summary["counts"]["excluded_entries"] == 0
    assert build_summary["counts"]["legacy_entries_excluded"] == 0

    for rel in ("papers/index.html", "map/index.html"):
        html_txt = (site_dir / rel).read_text(encoding="utf-8")
        assert "data-excluded-entries-notice" not in html_txt
        assert "failed validation" not in html_txt


def test_bad_stored_entries_are_excluded_counted_named_written_warned_and_shown_on_site(
    tmp_path: Path, views: Path, reg: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    papers_root = tmp_path / "papers"
    good = _write_v02_entry(papers_root, "PMC0000811", contributor="fake_alice", n_claims=2)
    assert validate_entry(good, reg=reg) == []

    # Legacy 0.1 entry stays counted under legacy_entries_excluded, not excluded_entries
    shutil.copytree(V01_FIXTURE, papers_root / "PMC1072" / "PMC10724693")

    # Bad entry 1: malformed YAML in paper.yaml (stage: load)
    bad_yaml = papers_root / "PMC0000" / "PMC0000812"
    bad_yaml.mkdir(parents=True)
    (bad_yaml / "paper.yaml").write_text("schema_version: '0.2'\nkey: [unclosed\n", encoding="utf-8")

    # Bad entry 2: schema validation error in claims.yaml (stage: validate)
    bad_schema = _write_v02_entry(papers_root, "PMC0000813", contributor="fake_bob", n_claims=1)
    claims_doc = yaml.safe_load((bad_schema / "claims.yaml").read_text(encoding="utf-8"))
    claims_doc["claims"][0]["predicate"] = "invented_bad_predicate"
    (bad_schema / "claims.yaml").write_text(yaml.safe_dump(claims_doc, sort_keys=False), encoding="utf-8")

    # Bad entry 3: missing paper.yaml (only claims.yaml exists -> stage: load)
    missing_paper = papers_root / "PMC0000" / "PMC0000814"
    missing_paper.mkdir(parents=True)
    (missing_paper / "claims.yaml").write_text("schema_version: '0.2'\npaper_id: PMC0000814\nclaims: []\n", encoding="utf-8")

    # Bad entry 4: unreadable file (when non-root) or symlinked claims.yaml
    symlink_entry = _write_v02_entry(papers_root, "PMC0000815", contributor="fake_carol", n_claims=1)
    (symlink_entry / "claims.yaml").unlink()
    (symlink_entry / "claims.yaml").symlink_to(good / "claims.yaml")

    capsys.readouterr()
    exp_dir = tmp_path / "export"
    summary = export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    err = capsys.readouterr().err

    assert summary["counts"] == {"excluded_entries": 4, "legacy_entries_excluded": 1}
    assert len(summary["excluded_entries"]) == 4
    by_pid = {x["paper_id"]: x for x in summary["excluded_entries"]}
    assert set(by_pid) == {"PMC0000812", "PMC0000813", "PMC0000814", "PMC0000815"}
    assert by_pid["PMC0000812"]["stage"] == "load"
    assert by_pid["PMC0000812"]["folder"] == "PMC0000/PMC0000812"
    assert by_pid["PMC0000813"]["stage"] == "validate"
    assert by_pid["PMC0000814"]["stage"] == "load"
    assert by_pid["PMC0000815"]["stage"] == "validate"
    assert "symbolic link" in by_pid["PMC0000815"]["reason"]

    # Valid entry exported, excluded entries omitted from disease JSON, points.json, claims_map.json
    disease_doc = json.loads((exp_dir / "MONDO_0001734.json").read_text(encoding="utf-8"))
    exported_pids = {p["paper_id"] for p in disease_doc["papers"]}
    assert "PMC0000811" in exported_pids
    assert not (exported_pids & {"PMC0000812", "PMC0000813", "PMC0000814", "PMC0000815"})

    pts_doc = json.loads((exp_dir / "points.json").read_text(encoding="utf-8"))
    assert [r["contributor"] for r in pts_doc["rows"]] == ["fake_alice"]
    assert pts_doc["counts"]["entries_left_out"] == 1

    # index.json validates and matches exclusions.csv
    idx_doc = json.loads((exp_dir / "index.json").read_text(encoding="utf-8"))
    assert list(_site_index_validator().iter_errors(idx_doc)) == []
    assert idx_doc["excluded_entries"] == summary["excluded_entries"]
    assert idx_doc["counts"] == {"excluded_entries": 4, "legacy_entries_excluded": 1}

    with open(exp_dir / "exclusions.csv", newline="", encoding="utf-8") as fh:
        csv_rows = list(csv.DictReader(fh))
    assert csv_rows == [
        {k: item[k] for k in ("paper_id", "folder", "stage", "reason")}
        for item in summary["excluded_entries"]
    ]

    # stderr warning names every excluded entry
    assert "excluded 4 stored paper entries" in err
    for pid in ("PMC0000812", "PMC0000813", "PMC0000814", "PMC0000815"):
        assert pid in err

    # Built site shows factual notice on Papers and Map pages (and single-file claims_map specimen)
    site_dir = tmp_path / "dist"
    build_summary = web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT)
    assert build_summary["counts"]["excluded_entries"] == 4
    assert build_summary["counts"]["legacy_entries_excluded"] == 1

    spec_dir = tmp_path / "spec"
    web_build.build_single_file_specimens(exp_dir, spec_dir, repo_root=REPO_ROOT)

    for page_path in (
        site_dir / "papers" / "index.html",
        site_dir / "map" / "index.html",
        spec_dir / "claims_map.html",
    ):
        txt = page_path.read_text(encoding="utf-8")
        assert "data-excluded-entries-notice" in txt
        assert "4 stored paper entries were left out of this build" in txt
        for pid in ("PMC0000812", "PMC0000813", "PMC0000814", "PMC0000815"):
            assert pid in txt


@pytest.mark.skipif(os.geteuid() == 0, reason="chmod 000 is bypassed when running as root")
def test_unreadable_entry_file_is_excluded_without_crashing_export(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    _write_v02_entry(papers_root, "PMC0000821", contributor="fake_alice")
    unreadable = _write_v02_entry(papers_root, "PMC0000822", contributor="fake_bob")
    claims_path = unreadable / "claims.yaml"
    claims_path.chmod(0o000)
    try:
        exp_dir = tmp_path / "export"
        summary = export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
        assert summary["counts"]["excluded_entries"] == 1
        assert summary["excluded_entries"][0]["paper_id"] == "PMC0000822"
    finally:
        claims_path.chmod(0o644)


def test_demo_guard_all_failed_guard_and_web_validation_checks(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    # 1. Demo entry alongside a valid entry still aborts the build
    papers_demo = tmp_path / "papers_demo"
    _write_v02_entry(papers_demo, "PMC0000831", contributor="fake_alice")
    _write_v02_entry(papers_demo, "PMC0000832", contributor="demo_seed")
    with pytest.raises(ValueError, match="demo entry"):
        export_site_data([DISEASE], papers_demo, views, tmp_path / "out_demo", reg=reg)
    assert not (tmp_path / "out_demo").exists()

    # 2. If every entry fails validation, export_site_data fails hard rather than writing an empty site
    papers_all_bad = tmp_path / "papers_all_bad"
    for pid in ("PMC0000833", "PMC0000834"):
        d = papers_all_bad / pid[:7] / pid
        d.mkdir(parents=True)
        (d / "paper.yaml").write_text(":::bad_yaml:::[", encoding="utf-8")
    with pytest.raises(ValueError, match="all 2 stored entries"):
        export_site_data([DISEASE], papers_all_bad, views, tmp_path / "out_all_bad", reg=reg)
    assert not (tmp_path / "out_all_bad").exists()

    # 3. Web loader rejects mismatched excluded_entries count, demo IDs in excluded_entries, and escapes XSS
    papers_clean = tmp_path / "papers_clean"
    _write_v02_entry(papers_clean, "PMC0000835", contributor="fake_alice")
    exp_dir = tmp_path / "exp_clean"
    export_site_data([DISEASE], papers_clean, views, exp_dir, reg=reg)

    exp_bad_cnt = tmp_path / "exp_bad_cnt"
    shutil.copytree(exp_dir, exp_bad_cnt)
    idx = json.loads((exp_bad_cnt / "index.json").read_text(encoding="utf-8"))
    idx["counts"]["excluded_entries"] = 3
    (exp_bad_cnt / "index.json").write_text(json.dumps(idx), encoding="utf-8")
    with pytest.raises(ValueError, match="disagrees with excluded_entries"):
        web_build.build_first_slice(exp_bad_cnt, tmp_path / "dist_bad_cnt", repo_root=REPO_ROOT)

    exp_bad_demo = tmp_path / "exp_bad_demo"
    shutil.copytree(exp_dir, exp_bad_demo)
    idx2 = json.loads((exp_bad_demo / "index.json").read_text(encoding="utf-8"))
    idx2["excluded_entries"] = [{"paper_id": "PMC0000001", "folder": "x", "stage": "load", "reason": "bad"}]
    idx2["counts"]["excluded_entries"] = 1
    (exp_bad_demo / "index.json").write_text(json.dumps(idx2), encoding="utf-8")
    with pytest.raises(ValueError, match="demo paper"):
        web_build.build_first_slice(exp_bad_demo, tmp_path / "dist_bad_demo", repo_root=REPO_ROOT)

    exp_xss = tmp_path / "exp_xss"
    shutil.copytree(exp_dir, exp_xss)
    hostile = "<img src=x onerror=alert(1)><script>alert(2)</script>"
    idx3 = json.loads((exp_xss / "index.json").read_text(encoding="utf-8"))
    idx3["excluded_entries"] = [
        {"paper_id": "PMC0000836", "folder": "PMC0000/PMC0000836", "stage": "validate", "reason": hostile}
    ]
    idx3["counts"]["excluded_entries"] = 1
    (exp_xss / "index.json").write_text(json.dumps(idx3), encoding="utf-8")
    dist_xss = tmp_path / "dist_xss"
    web_build.build_first_slice(exp_xss, dist_xss, repo_root=REPO_ROOT)
    for rel in ("papers/index.html", "map/index.html"):
        txt = (dist_xss / rel).read_text(encoding="utf-8")
        assert "<script>alert(2)</script>" not in txt
        assert "<img src=x" not in txt
        assert web_build.e(hostile) in txt


def test_ci_workflow_checks_every_stored_entry_on_checker_schema_registry_or_main(tmp_path: Path) -> None:
    raw = CI_WORKFLOW.read_text(encoding="utf-8")
    ci = yaml.safe_load(raw)
    job = ci["jobs"]["check-stored-papers"]
    assert job.get("permissions", ci["permissions"]) == {"contents": "read"}
    script = "\n".join(s.get("run", "") for s in job["steps"])
    assert 'a4b check-paper "$d" --no-fetch' in script
    assert "find papers" in script
    assert "src/a4b|schema|registry" in script

    scope_step = next(s for s in job["steps"] if s.get("id") == "scope")
    # Exercise scope logic against a real temporary git repository
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "user@example.org"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)
    base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    # PR changing only docs/ -> run=false
    subprocess.run(["git", "checkout", "-b", "docs-only"], cwd=repo, check=True, capture_output=True)
    (repo / "docs").mkdir()
    (repo / "docs" / "note.md").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "docs"], cwd=repo, check=True, capture_output=True)
    docs_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    out_docs = tmp_path / "out_docs"
    subprocess.run(
        ["bash", "-e", "-c", scope_step["run"]],
        cwd=repo,
        env={"GITHUB_OUTPUT": str(out_docs), "EVENT_NAME": "pull_request", "BASE_SHA": base_sha, "HEAD_SHA": docs_sha,
             "PATH": os.environ["PATH"]},
        check=True,
    )
    assert out_docs.read_text(encoding="utf-8").strip() == "run=false"

    # Push on main -> run=true regardless of diff
    out_push = tmp_path / "out_push"
    subprocess.run(
        ["bash", "-e", "-c", scope_step["run"]],
        cwd=repo,
        env={"GITHUB_OUTPUT": str(out_push), "EVENT_NAME": "push", "BASE_SHA": "", "HEAD_SHA": "",
             "PATH": os.environ["PATH"]},
        check=True,
    )
    assert out_push.read_text(encoding="utf-8").strip() == "run=true"

    # PR changing src/a4b/, schema/, or registry/ -> run=true
    for idx_i, rel_path in enumerate(("src/a4b/site.py", "schema/v0.2/paper.schema.json", "registry/seed_terms.yaml")):
        subprocess.run(["git", "checkout", "-b", f"trig-{idx_i}", "main"], cwd=repo, check=True, capture_output=True)
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("changed\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", rel_path], cwd=repo, check=True, capture_output=True)
        head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        out_trig = tmp_path / f"out_trig_{idx_i}"
        subprocess.run(
            ["bash", "-e", "-c", scope_step["run"]],
            cwd=repo,
            env={"GITHUB_OUTPUT": str(out_trig), "EVENT_NAME": "pull_request", "BASE_SHA": base_sha, "HEAD_SHA": head_sha,
                 "PATH": os.environ["PATH"]},
            check=True,
        )
        assert out_trig.read_text(encoding="utf-8").strip() == "run=true", rel_path
