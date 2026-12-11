"""KAN-206: stored, checksummed open-core Open Targets views, offline materialization, and PR refresh workflow."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import ci_paper_gate as gate  # noqa: E402
import verify_ot_slice as vos  # noqa: E402
from a4b.compiler import disease_query, materialize_open_core_views  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402

OLD_RAW_SLICE = REPO_ROOT / "imports" / "open_targets" / "MONDO_0001734"
STORED_VIEWS = REPO_ROOT / "imports" / "open_targets_open_core" / "MONDO_0001734"
TINY_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
VERIFIER_SCRIPT = REPO_ROOT / "scripts" / "verify_ot_slice.py"
PAGES_YML = REPO_ROOT / ".github" / "workflows" / "pages.yml"
HEALTH_YML = REPO_ROOT / ".github" / "workflows" / "health_check.yml"
REFRESH_YML = REPO_ROOT / ".github" / "workflows" / "refresh_ot_slice.yml"

FORBIDDEN_NON_OPEN_CORE_SOURCES = {
    "genomics_england",
    "cancer_gene_census",
    "gene2phenotype",
    "europepmc",
    "clinical_precedence",
    "tabula_sapiens",
    "PRIDE",
    "pride",
    "ttd",
    "TTD",
    "chembl",
}


pytestmark = pytest.mark.usefixtures("no_network")

def test_raw_slice_removed_and_open_core_views_pass_verifier_in_isolated_stdlib_mode() -> None:
    assert not OLD_RAW_SLICE.exists(), f"{OLD_RAW_SLICE} raw Open Targets files must be removed"
    assert STORED_VIEWS.is_dir()

    actual_names = sorted(p.name for p in STORED_VIEWS.iterdir())
    assert actual_names == [
        "edges_open_core.json",
        "levels_open_core.json",
        "manifest.json",
        "view_meta.json",
    ]

    summary = vos.verify_ot_slice(STORED_VIEWS, disease_id="MONDO_0001734", mode="views")
    assert summary["format"] == "open_core_views_v1"
    assert summary["disease_id"] == "MONDO:0001734"
    assert summary["release"] == "26.09"
    assert summary["layer"] == "open_core"
    assert summary["file_count"] == 3
    assert summary["n_edges"] == 788
    assert summary["n_levels"] == 1650
    assert summary["total_bytes"] > 100_000

    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            str(VERIFIER_SCRIPT),
            str(STORED_VIEWS),
            "--disease-id",
            "MONDO_0001734",
            "--mode",
            "views",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    cli_summary = json.loads(proc.stdout)
    assert cli_summary == summary

    manifest = json.loads((STORED_VIEWS / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["layer"] == "open_core"
    assert manifest["format"] == "open_core_views_v1"
    assert manifest["license"] == "per-source open_core terms (see view_meta.licence_label and LICENSE-DATA.md)"
    for fname in ("edges_open_core.json", "levels_open_core.json"):
        rows = json.loads((STORED_VIEWS / fname).read_text(encoding="utf-8"))
        assert len(rows) > 0
        assert all(r["licence_layer"] == "open_core" for r in rows)
        sources = {r["original_source"] for r in rows}
        assert sources.isdisjoint(FORBIDDEN_NON_OPEN_CORE_SOURCES), sources
        if fname == "edges_open_core.json":
            ot_rows = [r for r in rows if r["original_source"] == "open_targets"]
            assert len(ot_rows) > 0
            for r in ot_rows:
                combines = json.loads(r["source_detail"])["combines_datasources"]
                assert combines and set(combines).isdisjoint(FORBIDDEN_NON_OPEN_CORE_SOURCES), combines


@pytest.mark.slow
def test_stored_open_core_views_materialize_offline_and_export_site_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    views_dir = tmp_path / "views"
    views_summary = materialize_open_core_views(STORED_VIEWS, views_dir)
    assert "edges_open_core.sqlite" in views_summary["views"]
    assert not (views_dir / "edges_share_alike.sqlite").exists()
    assert not (views_dir / "edges_restricted.sqlite").exists()
    assert not (views_dir / "edges_unreviewed.sqlite").exists()

    result = disease_query(views_dir, "MONDO:0001734", layer="open_core")
    assert [g["symbol"] for g in result["genes"][:2]] == ["TSC2", "TSC1"]

    export_dir = tmp_path / "export"
    release_dir = tmp_path / "release"
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1764936000")
    monkeypatch.setenv("GITHUB_SHA", "ff3a342")
    reg = Registry.load(REPO_ROOT)
    exp = export_site_data(
        ["MONDO:0001734"],
        REPO_ROOT / "papers",
        views_dir,
        export_dir,
        reg=reg,
        release_dir=release_dir,
        repo_root=REPO_ROOT,
    )
    assert exp["layers"] == ["open_core"]
    assert exp["diseases"][0]["genes"] == len(result["genes"])
    assert exp["map_release"]["paper_count"] > 0
    assert exp["map_release"]["claim_count"] > 0
    assert (release_dir / "a4b_map.sqlite").is_file()


def test_verifier_and_materializer_refuse_tamper_forbidden_sources_missing_extra_and_symlink(
    tmp_path: Path,
) -> None:
    # 1. Raw slice tamper, missing, extra, subdir, symlink, mismatch (preserved for unit fixtures)
    tampered = tmp_path / "tampered"
    shutil.copytree(TINY_FIXTURE, tampered)
    drugs_path = tampered / "drugs.json"
    drugs_path.write_text(
        drugs_path.read_text(encoding="utf-8").replace("SYNTHDRUG GAMMA", "SYNTHDRUG GAMMAZ"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="sha256 mismatch"):
        vos.verify_ot_slice(tampered, disease_id="MONDO_9999001")
    proc = subprocess.run(
        [sys.executable, "-I", str(VERIFIER_SCRIPT), str(tampered), "--disease-id", "MONDO_9999001"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1 and "sha256 mismatch" in proc.stderr

    missing = tmp_path / "missing"
    shutil.copytree(TINY_FIXTURE, missing)
    (missing / "drugs.json").unlink()
    with pytest.raises(ValueError, match=r"missing 1 expected file\(s\): \['drugs.json'\]"):
        vos.verify_ot_slice(missing)

    extra = tmp_path / "extra"
    shutil.copytree(TINY_FIXTURE, extra)
    (extra / "unexpected.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match=r"unexpected extra file\(s\)"):
        vos.verify_ot_slice(extra)

    subdir = tmp_path / "subdir"
    shutil.copytree(TINY_FIXTURE, subdir)
    (subdir / "nested").mkdir()
    with pytest.raises(ValueError, match="unexpected subdirectory"):
        vos.verify_ot_slice(subdir)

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

    with pytest.raises(ValueError, match="disease_id"):
        vos.verify_ot_slice(TINY_FIXTURE, disease_id="MONDO_9999999")

    # 2. Views mode tamper, missing, extra, symlink, and non-open-core source/layer enforcement
    views_copy = tmp_path / "views_tampered"
    shutil.copytree(STORED_VIEWS, views_copy)
    edges_p = views_copy / "edges_open_core.json"
    edges_p.write_text(edges_p.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(ValueError, match="sha256 mismatch"):
        vos.verify_ot_slice(views_copy, mode="views")
    with pytest.raises(ValueError, match="sha256 mismatch"):
        materialize_open_core_views(views_copy, tmp_path / "out_tampered")

    views_forbidden = tmp_path / "views_forbidden"
    shutil.copytree(STORED_VIEWS, views_forbidden)
    edges_rows = json.loads((views_forbidden / "edges_open_core.json").read_text(encoding="utf-8"))
    edges_rows[0]["original_source"] = "genomics_england"
    new_edges_txt = json.dumps(edges_rows, indent=1, sort_keys=True) + "\n"
    (views_forbidden / "edges_open_core.json").write_text(new_edges_txt, encoding="utf-8")
    vm = json.loads((views_forbidden / "manifest.json").read_text(encoding="utf-8"))
    vm["sha256"]["edges_open_core.json"] = hashlib.sha256(new_edges_txt.encode("utf-8")).hexdigest()
    (views_forbidden / "manifest.json").write_text(json.dumps(vm, indent=1) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="disallowed"):
        vos.verify_ot_slice(views_forbidden, mode="views")
    with pytest.raises(ValueError, match="disallowed"):
        materialize_open_core_views(views_forbidden, tmp_path / "out_forbidden")

    views_extra = tmp_path / "views_extra"
    shutil.copytree(STORED_VIEWS, views_extra)
    (views_extra / "edges_restricted.sqlite").write_text("bad", encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected extra file"):
        vos.verify_ot_slice(views_extra, mode="views")
    with pytest.raises(ValueError, match="entries"):
        materialize_open_core_views(views_extra, tmp_path / "out_extra")

    # Mode mismatch checks
    with pytest.raises(ValueError, match="open_core_views_v1"):
        vos.verify_ot_slice(TINY_FIXTURE, mode="views")
    with pytest.raises(ValueError, match="expected raw slice"):
        vos.verify_ot_slice(STORED_VIEWS, mode="raw")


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
        "MONDO_9999001",
        "--github-output",
        str(gh_out_noop),
    ])
    assert rc == 0
    assert "changed=false" in gh_out_noop.read_text(encoding="utf-8").splitlines()
    assert json.loads((dest / "manifest.json").read_text(encoding="utf-8"))["fetched_at"] != m1["fetched_at"]

    src2 = tmp_path / "src2"
    shutil.copytree(TINY_FIXTURE, src2)
    stale_name = "evidence_ENSG99900000003_clinical_precedence.json"
    (src2 / stale_name).unlink()
    new_drugs = (src2 / "drugs.json").read_text(encoding="utf-8").replace("SYNTHDRUG GAMMA", "SYNTHDRUG GAMMA V2")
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
        "MONDO_9999001",
        "--github-output",
        str(gh_out_chg),
    ])
    assert rc == 0
    lines = gh_out_chg.read_text(encoding="utf-8").splitlines()
    assert "changed=true" in lines
    assert "release=26.12" in lines
    assert not (dest / stale_name).exists()
    assert vos.verify_ot_slice(dest, disease_id="MONDO_9999001")["release"] == "26.12"


def test_sync_views_noop_and_release_bump(tmp_path: Path) -> None:
    dest = tmp_path / "views_dest"
    src1 = tmp_path / "views_src1"
    shutil.copytree(STORED_VIEWS, dest)
    shutil.copytree(STORED_VIEWS, src1)

    gh_noop = tmp_path / "gh_views_noop"
    rc = vos.main([
        str(dest),
        "--sync-from",
        str(src1),
        "--disease-id",
        "MONDO_0001734",
        "--mode",
        "views",
        "--github-output",
        str(gh_noop),
    ])
    assert rc == 0
    assert "changed=false" in gh_noop.read_text(encoding="utf-8").splitlines()

    src2 = tmp_path / "views_src2"
    shutil.copytree(STORED_VIEWS, src2)
    m2 = json.loads((src2 / "manifest.json").read_text(encoding="utf-8"))
    m2["release"] = "26.12"
    (src2 / "manifest.json").write_text(json.dumps(m2, indent=1) + "\n", encoding="utf-8")
    gh_chg = tmp_path / "gh_views_chg"
    rc = vos.main([
        str(dest),
        "--sync-from",
        str(src2),
        "--disease-id",
        "MONDO_0001734",
        "--mode",
        "views",
        "--github-output",
        str(gh_chg),
    ])
    assert rc == 0
    lines = gh_chg.read_text(encoding="utf-8").splitlines()
    assert "changed=true" in lines and "release=26.12" in lines


def test_pages_and_health_check_use_open_core_views_with_no_live_fetch() -> None:
    for path in (PAGES_YML, HEALTH_YML):
        raw = path.read_text(encoding="utf-8")
        assert "fetch_open_targets_slice.py" not in raw, f"{path.name} must not call live Open Targets fetch"
        assert "_ot_cache" not in raw, f"{path.name} must not depend on _ot_cache"
        assert "open-targets-v1-MONDO_0001734" not in raw
        assert "imports/open_targets/MONDO_0001734" not in raw
        assert "ot-build-tables" not in raw
        assert (
            'python -I scripts/verify_ot_slice.py "imports/open_targets_open_core/$d" --disease-id "$d" --mode views'
            in raw
        )
        assert 'a4b ot-materialize-views "${SRC_DIRS[@]}" --out-dir _site_work/views' in raw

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
    assert "imports/open_targets/MONDO_0001734" not in raw

    triggers = wf.get("on") or wf.get(True)
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert len(triggers["schedule"]) == 1 and "cron" in triggers["schedule"][0]

    assert wf["permissions"] == {}
    assert wf["concurrency"] == {"group": "refresh-ot-slice", "cancel-in-progress": False}
    assert set(wf["jobs"]) == {"build", "open-pr"}

    build_job = wf["jobs"]["build"]
    pr_job = wf["jobs"]["open-pr"]
    assert build_job["if"] == "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'"
    assert build_job["permissions"] == {"contents": "read"}
    assert pr_job["if"] == "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main' && needs.build.outputs.changed == 'true'"
    assert pr_job["needs"] == "build"
    assert pr_job["permissions"] == {"contents": "write", "pull-requests": "write"}

    sha_pin_re = re.compile(r"^actions/[A-Za-z0-9/_-]+@[0-9a-f]{40}$")
    pages_shas = {
        s["uses"].split("@", 1)[0]: s["uses"]
        for j in pages_wf["jobs"].values()
        for s in j["steps"]
        if "uses" in s
    }

    for jname, job in (("build", build_job), ("open-pr", pr_job)):
        for step in job["steps"]:
            if "uses" in step:
                uses = step["uses"]
                assert sha_pin_re.fullmatch(uses), f"{jname}: unpinned action {uses!r}"
                action_name = uses.split("@", 1)[0]
                if action_name in pages_shas:
                    assert uses == pages_shas[action_name]
                if action_name == "actions/checkout":
                    step_with = step.get("with") or {}
                    assert "ref" not in step_with
                    assert step_with.get("persist-credentials") is False
            if "run" in step:
                assert "${{" not in step["run"], f"{jname}: raw GitHub expression inside run block"

    assert wf["env"]["OT_MIN_PAPERS"] == "2"
    assert wf["env"]["OT_MAX_DISEASES"] == "25"
    assert "needs.build.outputs.release" not in raw
    assert "needs.build.outputs.diseases" not in raw
    assert "needs.build.outputs.added" not in raw

    pr_sync_step = next(s for s in pr_job["steps"] if s.get("id") == "sync")
    assert '--github-output "$GITHUB_OUTPUT"' in pr_sync_step["run"]
    pr_step = pr_job["steps"][-1]
    assert pr_step["env"]["OT_RELEASE"] == "${{ steps.sync.outputs.release }}"
    assert pr_step["env"]["OT_DISEASES"] == "${{ steps.sync.outputs.diseases }}"
    assert pr_step["env"]["OT_ADDED"] == "${{ steps.sync.outputs.added }}"
    assert pr_step["env"]["OT_UPDATED"] == "${{ steps.sync.outputs.updated }}"
    assert 'if ! [[ "$OT_RELEASE" =~ ^' in pr_step["run"]
    assert 'if ! [[ "$OT_DISEASES" =~ ^' in pr_step["run"]
    assert 'if ! [[ "$OT_ADDED" =~ ^' in pr_step["run"]
    assert 'if ! [[ "$OT_UPDATED" =~ ^' in pr_step["run"]
    assert 'if ! [[ "$OT_EXCLUDED" =~ ^' in pr_step["run"]

    build_run = "\n".join(s.get("run", "") for s in build_job["steps"])
    pr_run = "\n".join(s.get("run", "") for s in pr_job["steps"])
    assert "pip install" in build_run
    assert "pip install" not in pr_run and "pip " not in pr_run, "open-pr write job must not run pip install"
    assert "a4b diseases --root . > _ot_work/existing.txt" in build_run
    assert "a4b sync-diseases --root ." in build_run
    assert 'scripts/fetch_open_targets_slice.py "$OT_DISEASE"' in build_run
    assert "a4b compile-edges --tables-dir" in build_run and "--combine open_core" in build_run
    assert "a4b ot-export-open-core-views" in build_run
    assert "python -I scripts/verify_ot_slice.py _ot_bundle --verify-bundle" in build_run
    assert "python -I scripts/verify_ot_slice.py imports/open_targets_open_core --sync-bundle _ot_bundle" in build_run
    assert "python -I scripts/verify_ot_slice.py _open_core_bundle --verify-bundle" in pr_run
    assert "python -I scripts/verify_ot_slice.py imports/open_targets_open_core --sync-bundle _open_core_bundle" in pr_run
    assert "exclusions.tsv" in build_run
    # W04: failing on an already-listed existing disease must fail hard (exit 1)
    assert 'if grep -Fxq "$OT_DISEASE" _ot_work/existing.txt; then' in build_run
    assert 'Existing listed disease ${OT_DISEASE} failed (${FAIL_REASON}); failing hard' in build_run
    fetch_fail_block = build_run.split('if grep -Fxq "$OT_DISEASE" _ot_work/existing.txt; then', 1)[1].split("fi", 1)[0]
    assert "exit 1" in fetch_fail_block
    # W04b: failing on a newly qualifying disease records it in _ot_work/exclusions.tsv and exports excluded outputs
    assert "printf '%s\\t%s\\n' \"$OT_DISEASE\" \"$FAIL_REASON\" >> _ot_work/exclusions.tsv" in build_run
    assert 'Skipping newly qualifying disease ${OT_DISEASE} (${FAIL_REASON}); recorded in _ot_work/exclusions.tsv' in build_run
    assert 'printf \'excluded=%s\\n\' "$EXCLUDED_ENTRIES" >> "$GITHUB_OUTPUT"' in build_run
    assert 'printf \'excluded_count=%s\\n\' "$EXCLUDED_COUNT" >> "$GITHUB_OUTPUT"' in build_run
    # W08: artifact upload path and name pinned to imports/open_targets_open_core/
    upload_step = next(s for s in build_job["steps"] if str(s.get("uses", "")).startswith("actions/upload-artifact@"))
    assert upload_step["if"] == "steps.sync.outputs.changed == 'true'"
    assert upload_step["with"]["name"] == "open-core-views-bundle"
    assert upload_step["with"]["path"] == "imports/open_targets_open_core/"
    assert upload_step["with"]["if-no-files-found"] == "error"
    download_step = next(s for s in pr_job["steps"] if str(s.get("uses", "")).startswith("actions/download-artifact@"))
    assert download_step["with"]["name"] == "open-core-views-bundle"
    assert download_step["with"]["path"] == "_open_core_bundle"
    assert "scripts/check_path_leaks.py imports/open_targets_open_core" in pr_run
    assert "core.hooksPath=/dev/null" in pr_run
    assert "git -c core.hooksPath=/dev/null add imports/open_targets_open_core" in pr_run
    assert r'newly added: \`${ADDED_NOTE}\`' in pr_run
    assert r'updated: \`${UPDATED_NOTE}\`' in pr_run
    assert r'excluded/cut: \`${EXCLUDED_NOTE}\`' in pr_run
    assert "gh pr create" in pr_run
    assert "gh pr edit" in pr_run
    assert "HEAD:refs/heads/${BRANCH}" in pr_run
    assert "push origin main" not in pr_run


def _resign_views(views_dir: Path) -> None:
    manifest = json.loads((views_dir / "manifest.json").read_text(encoding="utf-8"))
    for name in ("edges_open_core.json", "levels_open_core.json", "view_meta.json"):
        manifest["sha256"][name] = hashlib.sha256((views_dir / name).read_bytes()).hexdigest()
    (views_dir / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")


def test_verifier_fails_loudly_when_licence_table_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """V1: missing open_targets_sources.tsv must fail loudly instead of falling back to hardcoded sources."""
    monkeypatch.setattr(vos, "LICENCE_TABLE", tmp_path / "missing_open_targets_sources.tsv")
    with pytest.raises(FileNotFoundError, match="open_targets_sources.tsv"):
        vos.verify_ot_slice(STORED_VIEWS, disease_id="MONDO:0001734", mode="views")


def test_views_verifier_and_materializer_enforce_strict_manifest_json_and_types(tmp_path: Path) -> None:
    """L1, L2, V2, V3, C1, C2: strict manifest keys/fields, NaN refusal, combines_datasources, and typed bounds."""
    # 1. Unexpected top-level key, bad release (newline injection), bad disease_id, wrong license, mismatched sources/counts
    for mutator, err_match in (
        (lambda m: m.update(extra_key="bad"), "unexpected top-level"),
        (lambda m: m.update(release="26.09\nchanged=false"), "release"),
        (lambda m: m.update(disease_id="MONDO_0001734"), "disease_id"),
        (lambda m: m.update(license="CC0 1.0 only"), "license"),
        (lambda m: m.update(sources=["eva"]), "sources"),
        (lambda m: m.update(n_edges=True), "n_edges"),
    ):
        d = tmp_path / f"bad_m_{err_match}"
        shutil.copytree(STORED_VIEWS, d)
        m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        mutator(m)
        (d / "manifest.json").write_text(json.dumps(m, indent=1) + "\n", encoding="utf-8")
        with pytest.raises(ValueError, match=err_match):
            vos.verify_ot_slice(d, mode="views")
        with pytest.raises(ValueError, match=err_match):
            materialize_open_core_views(d, tmp_path / f"out_m_{err_match}")

    # 2. L2: open_targets row combining a non-open_core datasource must be refused
    d_l2 = tmp_path / "bad_combines"
    shutil.copytree(STORED_VIEWS, d_l2)
    edges = json.loads((d_l2 / "edges_open_core.json").read_text(encoding="utf-8"))
    ot_idx = next(i for i, r in enumerate(edges) if r["original_source"] == "open_targets")
    edges[ot_idx]["source_detail"] = json.dumps({"combines_datasources": ["eva", "europepmc"]})
    (d_l2 / "edges_open_core.json").write_text(json.dumps(edges, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    _resign_views(d_l2)
    with pytest.raises(ValueError, match="combines_datasources"):
        vos.verify_ot_slice(d_l2, mode="views")
    with pytest.raises(ValueError, match="combines_datasources"):
        materialize_open_core_views(d_l2, tmp_path / "out_combines")

    # 3. V3: NaN/Infinity in JSON and bool/float in view_meta.n_edges refused cleanly as ValueError
    d_nan = tmp_path / "bad_nan"
    shutil.copytree(STORED_VIEWS, d_nan)
    edges_nan = json.loads((d_nan / "edges_open_core.json").read_text(encoding="utf-8"))
    edges_nan[0]["score"] = float("nan")
    (d_nan / "edges_open_core.json").write_text(json.dumps(edges_nan, indent=1, allow_nan=True) + "\n", encoding="utf-8")
    _resign_views(d_nan)
    with pytest.raises(ValueError, match="non-finite"):
        vos.verify_ot_slice(d_nan, mode="views")
    with pytest.raises(ValueError, match="non-finite"):
        materialize_open_core_views(d_nan, tmp_path / "out_nan")

    d_meta = tmp_path / "bad_meta_count"
    shutil.copytree(STORED_VIEWS, d_meta)
    vm_doc = json.loads((d_meta / "view_meta.json").read_text(encoding="utf-8"))
    vm_doc["n_edges"] = True
    (d_meta / "view_meta.json").write_text(json.dumps(vm_doc, indent=1) + "\n", encoding="utf-8")
    _resign_views(d_meta)
    with pytest.raises(ValueError, match="non-negative integer"):
        vos.verify_ot_slice(d_meta, mode="views")
    with pytest.raises(ValueError, match="non-negative integer"):
        materialize_open_core_views(d_meta, tmp_path / "out_meta_count")

    # 4. C1: per-column types (no bools/strings in REAL, no lists in TEXT) and score/value bounds
    for idx, (fname, mutator, err_match) in enumerate((
        ("edges_open_core.json", lambda rows: rows[0].__setitem__("score", "0.5"), "finite number"),
        ("edges_open_core.json", lambda rows: rows[0].__setitem__("score", True), "finite number"),
        ("edges_open_core.json", lambda rows: rows[0].__setitem__("score", 1.5), "out of \\[0, 1\\] bounds"),
        ("edges_open_core.json", lambda rows: rows[0].__setitem__("subject_name", ["TSC2"]), "must be a string"),
        ("levels_open_core.json", lambda rows: rows[0].__setitem__("value", -0.1), "must be >= 0"),
    )):
        dc = tmp_path / f"bad_c1_{idx}"
        shutil.copytree(STORED_VIEWS, dc)
        rows = json.loads((dc / fname).read_text(encoding="utf-8"))
        mutator(rows)
        (dc / fname).write_text(json.dumps(rows, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        _resign_views(dc)
        with pytest.raises(ValueError, match=err_match):
            materialize_open_core_views(dc, tmp_path / f"out_c1_{idx}")


def test_ci_paper_gate_step3_refuses_loudly_when_open_core_views_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KAN-217 R3 condition: a missing disease list must refuse loudly, never skip."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / "scripts" / "check_path_leaks.py", repo / "scripts" / "check_path_leaks.py")
    shutil.copytree(REPO_ROOT / "schema", repo / "schema")
    (repo / "papers").mkdir()

    v03_entry = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.3" / "papers" / "PMC0000" / "PMC0000003"
    raw_blobs = {n: (v03_entry / n).read_bytes() for n in ("paper.yaml", "experiments.yaml", "claims.yaml")}
    cls = gate.FileClassification(
        kind="new",
        pmcid="PMC0000003",
        shard="PMC0000",
        folder="papers/PMC0000/PMC0000003",
        files_by_name={n: {"filename": f"papers/PMC0000/PMC0000003/{n}"} for n in ("paper.yaml", "experiments.yaml", "claims.yaml")},
    )

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "check-paper" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({
                    "result": "passed",
                    "text_source": "fetched",
                    "identity": "checked against the article's own identifiers",
                    "licence": "checked against Europe PMC",
                    "errors": [],
                }),
                stderr="",
            )
        if "check_path_leaks.py" in " ".join(cmd):
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"scanned_count": 3, "skipped_count": 0, "hits": []}), stderr=""
            )
        raise AssertionError(f"unexpected subprocess command: {cmd}")

    reg = Registry.load(REPO_ROOT)
    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls_, *a, **kw: reg))

    out, errs = gate._stage_and_check_entry(repo, cls, raw_blobs)
    assert out is None
    assert len(errs) == 1
    assert "site export dry-run failed" in errs[0]
    assert "ValueError" in errs[0]
    assert "imports/open_targets_open_core/diseases.txt is missing" in errs[0]
    assert str(tmp_path) not in errs[0]
