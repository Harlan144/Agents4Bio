"""KAN-206: stored, checksummed Open Targets slice, offline build, and weekly PR refresh workflow."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import verify_ot_slice as vos  # noqa: E402
from a4b.compiler import compile_edge_views, disease_query  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402

STORED_SLICE = REPO_ROOT / "imports" / "open_targets" / "MONDO_0001734"
TINY_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
VERIFIER_SCRIPT = REPO_ROOT / "scripts" / "verify_ot_slice.py"
PAGES_YML = REPO_ROOT / ".github" / "workflows" / "pages.yml"
HEALTH_YML = REPO_ROOT / ".github" / "workflows" / "health_check.yml"
REFRESH_YML = REPO_ROOT / ".github" / "workflows" / "refresh_ot_slice.yml"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: Any) -> Any:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


def test_stored_slice_passes_verifier_in_isolated_stdlib_mode() -> None:
    summary = vos.verify_ot_slice(STORED_SLICE, disease_id="MONDO_0001734")
    assert summary["disease_id"] == "MONDO_0001734"
    assert summary["release"] == "26.09"
    assert summary["file_count"] == 83
    assert summary["total_bytes"] > 1_000_000

    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            str(VERIFIER_SCRIPT),
            str(STORED_SLICE),
            "--disease-id",
            "MONDO_0001734",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    cli_summary = json.loads(proc.stdout)
    assert cli_summary == summary


def test_stored_slice_compiles_offline_to_tables_and_views(tmp_path: Path) -> None:
    tables_dir = tmp_path / "tables"
    views_dir = tmp_path / "views"
    summary = build_open_targets_tables(STORED_SLICE, tables_dir)
    assert summary["disease_id"] == "MONDO:0001734"
    assert summary["release"] == "26.09"
    assert summary["rows"]["assertions"] > 0
    assert summary["rows"]["evidence"] > 0
    assert summary["rows"]["levels"] > 0

    views_summary = compile_edge_views(tables_dir, views_dir)
    assert "edges_open_core.sqlite" in views_summary["views"]
    result = disease_query(views_dir, "MONDO:0001734", layer="open_core")
    assert [g["symbol"] for g in result["genes"][:2]] == ["TSC2", "TSC1"]


def test_verifier_fails_loudly_on_tamper_missing_extra_dir_and_symlink(tmp_path: Path) -> None:
    # 1. Tampered byte in a data file
    tampered = tmp_path / "tampered"
    shutil.copytree(TINY_FIXTURE, tampered)
    drugs_path = tampered / "drugs.json"
    drugs_path.write_text(drugs_path.read_text(encoding="utf-8").replace("EVEROLIMUS", "EVEROLIMUZ"), encoding="utf-8")
    with pytest.raises(ValueError, match="sha256 mismatch"):
        vos.verify_ot_slice(tampered, disease_id="MONDO_0001734")
    proc = subprocess.run(
        [sys.executable, "-I", str(VERIFIER_SCRIPT), str(tampered), "--disease-id", "MONDO_0001734"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1 and "sha256 mismatch" in proc.stderr

    # 2. Missing file
    missing = tmp_path / "missing"
    shutil.copytree(TINY_FIXTURE, missing)
    (missing / "drugs.json").unlink()
    with pytest.raises(ValueError, match=r"missing 1 expected file\(s\): \['drugs.json'\]"):
        vos.verify_ot_slice(missing)

    # 3. Unexpected extra file
    extra = tmp_path / "extra"
    shutil.copytree(TINY_FIXTURE, extra)
    (extra / "unexpected.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match=r"unexpected extra file\(s\)"):
        vos.verify_ot_slice(extra)

    # 4. Unexpected subdirectory
    subdir = tmp_path / "subdir"
    shutil.copytree(TINY_FIXTURE, subdir)
    (subdir / "nested").mkdir()
    with pytest.raises(ValueError, match="unexpected subdirectory"):
        vos.verify_ot_slice(subdir)

    # 5. Symlinked file and symlinked root
    linked_file = tmp_path / "linked_file"
    shutil.copytree(TINY_FIXTURE, linked_file)
    (linked_file / "drugs.json").unlink()
    (linked_file / "drugs.json").symlink_to(TINY_FIXTURE / "drugs.json")
    with pytest.raises(ValueError, match="symlink"):
        vos.verify_ot_slice(linked_file)

    linked_root = tmp_path / "linked_root"
    linked_root.symlink_to(TINY_FIXTURE)
    with pytest.raises(ValueError, match="symlink"):
        vos.verify_ot_slice(linked_root)

    # 6. Wrong disease_id
    with pytest.raises(ValueError, match="disease_id"):
        vos.verify_ot_slice(TINY_FIXTURE, disease_id="MONDO_9999999")


def test_verifier_fails_on_manifest_request_sha_mismatch(tmp_path: Path) -> None:
    bad = tmp_path / "bad_manifest"
    shutil.copytree(TINY_FIXTURE, bad)
    manifest = json.loads((bad / "manifest.json").read_text(encoding="utf-8"))
    manifest["sha256"].pop("drugs.json")
    (bad / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="requests and sha256 keys differ"):
        vos.verify_ot_slice(bad)


def test_sync_skips_timestamp_only_diff_and_updates_when_data_changes(tmp_path: Path) -> None:
    dest = tmp_path / "stored"
    src1 = tmp_path / "src1"
    shutil.copytree(TINY_FIXTURE, dest)
    shutil.copytree(TINY_FIXTURE, src1)

    # Change only volatile fetch timestamp and pause_s -> no-op
    m1 = json.loads((src1 / "manifest.json").read_text(encoding="utf-8"))
    m1["fetched_at"] = "2026-12-10T06:17:00+00:00"
    m1["pause_s"] = 0.25
    (src1 / "manifest.json").write_text(json.dumps(m1, indent=1), encoding="utf-8")

    gh_out_noop = tmp_path / "gh_noop"
    rc = vos.main([
        str(dest),
        "--sync-from",
        str(src1),
        "--disease-id",
        "MONDO_0001734",
        "--github-output",
        str(gh_out_noop),
    ])
    assert rc == 0
    assert "changed=false" in gh_out_noop.read_text(encoding="utf-8").splitlines()
    assert json.loads((dest / "manifest.json").read_text(encoding="utf-8"))["fetched_at"] != m1["fetched_at"]

    # Real data change + release bump + removed stale file -> updates and cleans up stale file
    src2 = tmp_path / "src2"
    shutil.copytree(TINY_FIXTURE, src2)
    stale_name = "evidence_ENSG00000088832_clinical_precedence.json"
    (src2 / stale_name).unlink()
    new_drugs = (src2 / "drugs.json").read_text(encoding="utf-8").replace("EVEROLIMUS", "EVEROLIMUS_V2")
    (src2 / "drugs.json").write_text(new_drugs, encoding="utf-8")

    m2 = json.loads((src2 / "manifest.json").read_text(encoding="utf-8"))
    m2["release"] = "26.12"
    m2["requests"] = [r for r in m2["requests"] if r["file"] != stale_name]
    m2["sha256"].pop(stale_name)
    m2["sha256"]["drugs.json"] = hashlib.sha256(new_drugs.encode("utf-8")).hexdigest()
    (src2 / "manifest.json").write_text(json.dumps(m2, indent=1), encoding="utf-8")

    gh_out_chg = tmp_path / "gh_chg"
    rc = vos.main([
        str(dest),
        "--sync-from",
        str(src2),
        "--disease-id",
        "MONDO_0001734",
        "--github-output",
        str(gh_out_chg),
    ])
    assert rc == 0
    lines = gh_out_chg.read_text(encoding="utf-8").splitlines()
    assert "changed=true" in lines
    assert "release=26.12" in lines
    assert not (dest / stale_name).exists()
    assert vos.verify_ot_slice(dest, disease_id="MONDO_0001734")["release"] == "26.12"


def test_pages_and_health_check_use_stored_slice_with_no_live_fetch() -> None:
    for path in (PAGES_YML, HEALTH_YML):
        raw = path.read_text(encoding="utf-8")
        assert "fetch_open_targets_slice.py" not in raw, f"{path.name} must not call live Open Targets fetch"
        assert "_ot_cache" not in raw, f"{path.name} must not depend on _ot_cache"
        assert "open-targets-v1-MONDO_0001734" not in raw
        assert "python -I scripts/verify_ot_slice.py imports/open_targets/MONDO_0001734" in raw
        assert "a4b ot-build-tables imports/open_targets/MONDO_0001734 --out-dir _site_work/tables" in raw

    pages_doc = yaml.safe_load(PAGES_YML.read_text(encoding="utf-8"))
    triggers = pages_doc.get("on") or pages_doc.get(True)
    assert triggers["schedule"] == [{"cron": "*/15 * * * *"}]
    assert pages_doc["concurrency"] == {"group": "pages", "cancel-in-progress": False}
    assert pages_doc["permissions"] == {}
    assert pages_doc["jobs"]["build"]["if"] == "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'"
    assert pages_doc["jobs"]["deploy"]["if"] == "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'"


def test_refresh_ot_slice_workflow_security_and_pr_invariants() -> None:
    raw = REFRESH_YML.read_text(encoding="utf-8")
    wf = yaml.safe_load(raw)
    pages_wf = yaml.safe_load(PAGES_YML.read_text(encoding="utf-8"))

    assert "pull_request" not in raw
    assert "pull_request_target" not in raw

    triggers = wf.get("on") or wf.get(True)
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert len(triggers["schedule"]) == 1 and "cron" in triggers["schedule"][0]

    assert wf["permissions"] == {}
    assert wf["concurrency"] == {"group": "refresh-ot-slice", "cancel-in-progress": False}
    assert set(wf["jobs"]) == {"refresh"}

    job = wf["jobs"]["refresh"]
    assert job["if"] == "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'"
    assert job["permissions"] == {"contents": "write", "pull-requests": "write"}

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
        if "run" in step:
            assert "${{" not in step["run"], "raw GitHub expression inside run block"

    full_run = "\n".join(s.get("run", "") for s in job["steps"])
    assert "scripts/fetch_open_targets_slice.py MONDO_0001734" in full_run
    assert "scripts/verify_ot_slice.py imports/open_targets/MONDO_0001734" in full_run
    assert "--sync-from" in full_run
    assert "scripts/check_path_leaks.py imports/open_targets/MONDO_0001734" in full_run
    assert "gh pr create" in full_run
    assert "gh pr edit" in full_run
    assert "HEAD:refs/heads/${BRANCH}" in full_run
    assert "push origin main" not in full_run
