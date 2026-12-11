"""KAN-164: Format 0.3 with method_performance claims, lossless 0.2->0.3 upgrade,
hard graph isolation, and ci_paper_gate.py 0.3 enforcement."""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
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
from a4b import paper_check_v02, site  # noqa: E402
from a4b._sqlite import sqlite3  # noqa: E402
from a4b.cli import main as cli_main  # noqa: E402
from a4b.compiler import compile_map, dataset_ids_seen, method_performance_rows, normal_claim_rows  # noqa: E402
from a4b.disease_view import load_entries  # noqa: E402
from a4b.normaliser import load_entry, read_entry  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import (  # noqa: E402
    check_uniform_schema_version,
    upgrade_v02_to_v03,
    upgrade_v03_to_v04,
    validate_entry,
    validate_entry_docs,
)

V02_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.2"
V02_ENTRY = V02_FIXTURE / "papers" / "PMC0000" / "PMC0000001"
V03_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.3"
V03_ENTRY = V03_FIXTURE / "papers" / "PMC0000" / "PMC0000003"


@pytest.fixture(scope="module")
def reg(session_reg: Registry) -> Registry:
    return session_reg

def _base_v03_entry(paper_id: str = "PMC0000099", claims: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "paper": {
            "schema_version": "0.4",
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "paper_id": paper_id,
            "kind": "method_or_resource",
            "pmcid": paper_id,
            "title": "Fixture benchmark study of invented normalization and classifier methods",
            "year": 2026,
            "journal": None,
            "access_status": "open_access_reuse",
            "license": "CC-BY-4.0",
            "retracted": False,
            "provenance": {"contributor": "kan164_fixture", "agent": "a4b", "model": "none"},
        },
        "experiments": {
            "schema_version": "0.4",
            "paper_id": paper_id,
            "models": [],
            "contexts": [
                {
                    "context_id": "CTX_FIXTURE_BENCH",
                    "taxon": "NCBITaxon:9606",
                    "anatomy": [{"kind": "anatomy", "label": "fixture blood"}],
                    "cell_type": [],
                    "model_system": "human_in_vivo",
                    "sex": "mixed",
                    "age_or_stage": "not_reported",
                    "disease_state": {"kind": "disease", "label": "fixture disease A"},
                }
            ],
            "experiments": [
                {
                    "experiment_id": "EXP_FIXTURE_BENCH_01",
                    "locator": "Figure 2B",
                    "context_id": "CTX_FIXTURE_BENCH",
                    "design": "in_silico_reanalysis",
                    "assay": "UNRESOLVED:fixture bulk RNA assay",
                    "data_availability": {"kind": "not_deposited"},
                    "reported_n": 120,
                    "reported_unit": "donor",
                }
            ],
        },
        "claims": {
            "schema_version": "0.4",
            "paper_id": paper_id,
            "claims": claims if claims is not None else [_example_a()],
        },
    }


def _example_a() -> dict[str, Any]:
    return {
        "claim_id": "PMC0000099.c01",
        "claim_kind": "method_performance",
        "method": {"kind": "method", "label": "fixture relative count normalization"},
        "comparator": {"kind": "method", "label": "fixture unnormalized counts"},
        "comparison_outcome": "outperforms",
        "task": {
            "label": "predicting fixture age outcome from bulk RNA counts",
            "outcome_ref": {"kind": "measured_outcome", "label": "fixture age outcome", "unit": "years"},
        },
        "metrics": [
            {
                "name": "mae",
                "higher_is_better": False,
                "method_value": 4.2,
                "comparator_value": 6.1,
                "unit": "years",
                "p_value": {"value": 0.001, "relation": "below"},
            },
            {
                "name": "r",
                "higher_is_better": True,
                "method_value": 0.89,
                "comparator_value": 0.78,
            },
        ],
        "significance": "significant",
        "evaluation_split": "held_out_external",
        "split_notes": "Trained on fixture cohort A, evaluated on 3 held-out external cohorts",
        "is_authors_own_method": True,
        "context_id": "CTX_FIXTURE_BENCH",
        "backed_by": ["EXP_FIXTURE_BENCH_01"],
        "house_model_setting_ref": [
            {
                "setting": "models.count_normalization",
                "relation": "informs",
                "note": "Fixture relative normalization reduced cross-cohort error.",
            }
        ],
        "rests_on": "both",
        "locator": {
            "section": "Results",
            "figure_or_table": "Figure 2B",
            "quote": "Fixture relative count normalization reduced age MAE from 6.1 to 4.2 years on held-out cohorts (P < 0.001).",
        },
    }


def _example_b() -> dict[str, Any]:
    return {
        "claim_id": "PMC0000099.c02",
        "claim_kind": "method_performance",
        "method": {"kind": "method", "label": "fixture continuous monitoring assay A"},
        "comparator": {"kind": "method", "label": "fixture caregiver log B"},
        "comparison_outcome": "outperforms",
        "task": {
            "label": "detecting fixture clinical event A",
            "target_entity": {"kind": "phenotype", "label": "fixture clinical event A"},
        },
        "metrics": [
            {
                "name": "sensitivity",
                "higher_is_better": True,
                "method_value": 0.94,
                "comparator_value": 0.62,
                "p_value": {"value": 0.002, "relation": "equal"},
            }
        ],
        "significance": "significant",
        "evaluation_split": "authors_own_data",
        "is_authors_own_method": False,
        "context_id": "CTX_FIXTURE_BENCH",
        "backed_by": ["EXP_FIXTURE_BENCH_01"],
        "rests_on": "text",
        "locator": {
            "section": "Results",
            "quote": "Fixture continuous monitoring assay A detected fixture clinical event A with higher sensitivity than fixture caregiver log B (94% vs 62%, P = 0.002).",
        },
    }


def _example_c() -> dict[str, Any]:
    return {
        "claim_id": "PMC0000099.c03",
        "claim_kind": "method_performance",
        "method": {"kind": "method", "label": "fixture classifier C", "version": "v1.0"},
        "comparison_outcome": "standalone",
        "task": {
            "label": "classifying fixture disease A from plasma proteomics",
            "target_entity": {"kind": "disease", "label": "fixture disease A"},
        },
        "metrics": [
            {
                "name": "auc",
                "higher_is_better": True,
                "method_value": 0.87,
                "uncertainty": {"ci": {"low": 0.81, "high": 0.93, "level": 95}},
            }
        ],
        "significance": "not_tested",
        "evaluation_split": "cross_validation",
        "split_notes": "5-fold stratified cross-validation by donor",
        "is_authors_own_method": True,
        "context_id": "CTX_FIXTURE_BENCH",
        "backed_by": ["EXP_FIXTURE_BENCH_01"],
        "rests_on": "both",
        "locator": {
            "section": "Results",
            "figure_or_table": "Figure 4A",
            "quote": "Fixture classifier C achieved a 5-fold cross-validated AUC of 0.87 (95% CI 0.81-0.93).",
        },
    }


def _example_d() -> dict[str, Any]:
    return {
        "claim_id": "PMC0000099.c04",
        "claim_kind": "method_performance",
        "method": {"kind": "method", "label": "fixture deep model D"},
        "comparator": {"kind": "method", "label": "fixture linear baseline E"},
        "comparison_outcome": "mixed",
        "task": {
            "label": "predicting fixture survival outcome B",
            "outcome_ref": {"kind": "measured_outcome", "label": "fixture survival outcome B"},
        },
        "metrics": [
            {
                "name": "c_index",
                "higher_is_better": True,
                "method_value": 0.79,
                "comparator_value": 0.74,
                "p_value": {"value": 0.02, "relation": "equal"},
            },
            {
                "name": "brier_score",
                "higher_is_better": False,
                "method_value": 0.24,
                "comparator_value": 0.19,
                "p_value": {"value": 0.03, "relation": "equal"},
            },
        ],
        "significance": "significant",
        "evaluation_split": "held_out_internal",
        "split_notes": "80/20 donor-level train/test split",
        "is_authors_own_method": True,
        "context_id": "CTX_FIXTURE_BENCH",
        "backed_by": ["EXP_FIXTURE_BENCH_01"],
        "rests_on": "both",
        "locator": {
            "section": "Results",
            "figure_or_table": "Table 2",
            "quote": "Fixture deep model D improved C-index (0.79 vs 0.74, P = 0.02) but had worse calibration by Brier score (0.24 vs 0.19, P = 0.03).",
        },
    }


def _write_docs(dest: Path, docs: dict[str, Any]) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    for name, doc in docs.items():
        (dest / f"{name}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return dest


# ------------------------------------------------------------------ 1. Worked examples A-D


def test_worked_examples_a_to_d_validate_and_pass_check_paper(tmp_path: Path, reg: Registry, capsys: pytest.CaptureFixture[str]) -> None:
    claims = [_example_a(), _example_b(), _example_c(), _example_d()]
    docs = _base_v03_entry(claims=claims)
    assert validate_entry_docs(docs, REPO_ROOT, reg=reg) == []

    entry_dir = _write_docs(tmp_path / "papers" / "PMC0000" / "PMC0000099", docs)
    text_file = tmp_path / "paper.txt"
    text_file.write_text("\n\n".join(c["locator"]["quote"] for c in claims) + "\n", encoding="utf-8")

    code = cli_main(["check-paper", str(entry_dir), "--text", str(text_file), "--json"])
    result = json.loads(capsys.readouterr().out)
    assert (code, result["result"], result["errors"], result["marks"]) == (0, "passed", [], [])


def test_metric_with_null_method_value_and_numeric_delta_is_valid(reg: Registry) -> None:
    claim = _example_a()
    claim["metrics"] = [
        {"name": "delta_mae", "higher_is_better": False, "method_value": None, "delta": -1.9, "unit": "years"}
    ]
    docs = _base_v03_entry(claims=[claim])
    assert validate_entry_docs(docs, REPO_ROOT, reg=reg) == []


# ------------------------------------------------------------------ 2. Invalid / oversized method claims


@pytest.mark.parametrize(
    ("mutator", "expected_substr"),
    [
        (lambda c: c.update(comparison_outcome="standalone"), "comparator"),
        (lambda c: c.pop("comparator"), "comparator"),
        (lambda c: c.pop("evaluation_split"), "evaluation_split"),
        (lambda c: c.update(metrics=[]), "metrics"),
        (lambda c: c["metrics"][0].update(method_value=None, comparator_value=None), "method_value"),
        (lambda c: c["metrics"][0].update(method_value=float("nan")), "not of type 'number'"),
        (lambda c: c["metrics"][0].update(method_value=float("inf")), "not of type 'number'"),
        (lambda c: c["metrics"][0].update(p_value={"value": 0, "relation": "below"}), "no p value is below 0"),
        (lambda c: c["metrics"][0].update(p_value={"value": 1, "relation": "above"}), "no p value is above 1"),
        (lambda c: c["metrics"][0].update(p_adjust=1.5), "p_adjust"),
        (lambda c: c["metrics"][0].update(uncertainty={"ci": {"low": 5.0, "high": 3.0, "level": 95}}), "low (5.0)"),
        (lambda c: c["metrics"][0].update(uncertainty={"ci": {"low": 3.0, "high": 5.0, "level": 0.95}}), "level 95, not 0.95"),
        (lambda c: c["method"].update(label="x" * 201), "is too long"),
        (lambda c: c["method"].update(version="v" * 101), "is too long"),
        (lambda c: c["task"].update(label="t" * 501), "is too long"),
        (lambda c: c["metrics"][0].update(name="m" * 101), "is too long"),
        (lambda c: c["metrics"][0].update(unit="u" * 101), "is too long"),
        (lambda c: c.update(split_notes="s" * 501), "is too long"),
        (lambda c: c.update(notes="n" * 2001), "is too long"),
        (lambda c: c["house_model_setting_ref"][0].update(note="h" * 501), "is too long"),
        (lambda c: c.update(metrics=[{"name": f"m{i}", "higher_is_better": True, "method_value": 0.5} for i in range(21)]), "too long"),
        (lambda c: c.update(subject={"kind": "gene", "label": "FAKE_GENE_1"}), "subject"),
        (lambda c: c.update(predicate="increases"), "predicate"),
        (
            lambda c: c.update(
                metrics=[{"name": "mae", "higher_is_better": False, "method_value": 6.1, "comparator_value": 4.2}],
                comparison_outcome="outperforms",
            ),
            "no comparative metric favors method",
        ),
        (
            lambda c: c.update(
                metrics=[
                    {"name": "c_index", "higher_is_better": True, "method_value": 0.79, "comparator_value": 0.74},
                    {"name": "brier_score", "higher_is_better": False, "method_value": 0.24, "comparator_value": 0.19},
                ],
                comparison_outcome="outperforms",
            ),
            "must be 'mixed'",
        ),
    ],
)
def test_invalid_method_performance_claims_are_refused(reg: Registry, mutator: Any, expected_substr: str) -> None:
    claim = _example_a()
    mutator(claim)
    docs = _base_v03_entry(claims=[claim])
    errors = validate_entry_docs(docs, REPO_ROOT, reg=reg)
    assert errors, f"expected refusal mentioning {expected_substr!r}"
    assert any(expected_substr in e for e in errors), errors


def test_method_only_fields_forbidden_on_biological_claim(reg: Registry) -> None:
    docs = upgrade_v02_to_v03({
        name: yaml.safe_load((V02_ENTRY / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims")
    })
    docs["claims"]["claims"][0]["evaluation_split"] = "held_out_external"
    errors = validate_entry_docs(docs, REPO_ROOT, reg=reg)
    assert errors and any("evaluation_split" in e for e in errors), errors


def test_version_forbidden_on_non_method_entity(reg: Registry) -> None:
    claim = _example_c()
    claim["task"]["target_entity"]["version"] = "v1.0"
    docs = _base_v03_entry(claims=[claim])
    errors = validate_entry_docs(docs, REPO_ROOT, reg=reg)
    assert errors and any("version" in e or "method" in e for e in errors), errors


def test_unknown_assay_ref_is_refused_by_registry_check(reg: Registry) -> None:
    claim = _example_a()
    claim["task"]["assay_ref"] = "FIXTURE_ASSAY:0001"
    docs = _base_v03_entry(claims=[claim])
    errors = validate_entry_docs(docs, REPO_ROOT, reg=reg)
    assert errors and any("task.assay_ref" in e and "not an assay in the registry" in e for e in errors), errors


def test_control_and_bidi_chars_in_method_claim_refused_by_check_entry(tmp_path: Path) -> None:
    claim = _example_a()
    claim["method"]["label"] = "fixture\u202emethod"
    docs = _base_v03_entry(claims=[claim])
    entry_dir = _write_docs(tmp_path / "PMC0000099", docs)
    out = paper_check_v02.check_entry(entry_dir, fetch=False)
    assert out["result"] == "refused"
    assert any("disallowed control or format character" in e["message"] for e in out["errors"])


# ------------------------------------------------------------------ 3. Mixed 0.2/0.3 refusal


def test_mixed_02_03_folder_refused_everywhere(tmp_path: Path, reg: Registry, capsys: pytest.CaptureFixture[str]) -> None:
    entry_dir = tmp_path / "papers" / "PMC0000" / "PMC0000003"
    shutil.copytree(V03_ENTRY, entry_dir)
    # Downgrade only claims.yaml to 0.2 while paper.yaml and experiments.yaml stay 0.3
    cpath = entry_dir / "claims.yaml"
    cdoc = yaml.safe_load(cpath.read_text(encoding="utf-8"))
    cdoc["schema_version"] = "0.2"
    cpath.write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")

    docs = {n: yaml.safe_load((entry_dir / f"{n}.yaml").read_text(encoding="utf-8")) for n in ("paper", "experiments", "claims")}
    assert check_uniform_schema_version(docs)
    assert any("mixed schema_version" in e for e in validate_entry_docs(docs, REPO_ROOT, reg=reg))
    assert any("mixed schema_version" in e for e in validate_entry(entry_dir, REPO_ROOT, reg=reg))
    with pytest.raises(ValueError, match="mixed schema_version"):
        load_entry(entry_dir, reg, REPO_ROOT)

    out_check = paper_check_v02.check_entry(entry_dir, text_file=V03_FIXTURE / "paper.txt", fetch=False, allow_older_v02=True)
    assert out_check["result"] == "refused"
    assert any("mixed schema_version" in e["message"] for e in out_check["errors"])

    code = cli_main(["check-paper", str(entry_dir), "--text", str(V03_FIXTURE / "paper.txt"), "--json"])
    cli_out = json.loads(capsys.readouterr().out)
    assert code == 1 and cli_out["result"] == "refused"


# ------------------------------------------------------------------ 4. Lossless 0.2 -> 0.3 upgrade


def test_lossless_v02_to_v03_upgrade_preserves_input_and_frozen_rows(reg: Registry) -> None:
    raw = {n: yaml.safe_load((V02_ENTRY / f"{n}.yaml").read_text(encoding="utf-8")) for n in ("paper", "experiments", "claims")}
    snapshot = copy.deepcopy(raw)
    upgraded = upgrade_v02_to_v03(raw)
    assert raw == snapshot, "upgrade_v02_to_v03 must not mutate input"
    assert all(upgraded[n]["schema_version"] == "0.3" for n in ("paper", "experiments", "claims"))
    assert all(c["claim_kind"] == "biological" for c in upgraded["claims"]["claims"])
    assert validate_entry_docs(upgrade_v03_to_v04(upgraded), REPO_ROOT, reg=reg) == []

    entry = read_entry(V02_ENTRY, reg, REPO_ROOT)
    expected = json.loads((V02_FIXTURE / "expected_normal_rows.json").read_text(encoding="utf-8"))
    assert normal_claim_rows(entry, dataset_ids_seen([entry])[entry["paper_id"]]) == expected
    assert entry["method_performance_claims"] == []


# ------------------------------------------------------------------ 5. Hard graph isolation


@pytest.mark.slow
def test_hard_graph_isolation_zero_biological_edges_from_method_claims(tmp_path: Path, reg: Registry) -> None:
    claims = [_example_a(), _example_b(), _example_c(), _example_d()]
    claims[2]["task"]["target_entity"] = {"kind": "disease", "label": "fixture disease A"}
    docs = _base_v03_entry(paper_id="PMC0000099", claims=claims)

    root = tmp_path / "repo"
    root.mkdir()
    for name in ("registry", "schema"):
        (root / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    _write_docs(root / "papers" / "PMC0000" / "PMC0000099", docs)
    (tmp_path / "vectors").mkdir()

    summary = compile_map(tmp_path / "vectors", tmp_path / "a4b.sqlite", repo_root=root)
    assert summary["n_papers"] == 1
    assert summary["n_claims"] == 0
    assert summary["n_method_performance_claims"] == 4

    conn = sqlite3.connect(tmp_path / "a4b.sqlite")
    try:
        assert conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM claims_normalised").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM method_performance_claims").fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) FROM method_performance_metrics").fetchone()[0] == 6
        assert conn.execute("SELECT COUNT(*) FROM house_model_evidence").fetchone()[0] == 1
    finally:
        conn.close()

    # Disease view and site claims map emit ZERO biological claims/nodes/links
    [dv_entry] = load_entries(root / "papers", reg)
    assert dv_entry["claims"] == []
    assert len(dv_entry["method_performance_claims"]) == 4

    rows, years, left_out = site.claims_map_input(root / "papers", reg)
    cmap = site.claims_map(rows, years, left_out, reg)
    assert rows == []
    assert cmap["nodes"] == []
    assert cmap["links"] == []
    assert cmap["counts"]["claims"] == 0 and cmap["counts"]["edge"] == 0


# ------------------------------------------------------------------ 6. ci_paper_gate.py 0.3 enforcement


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_gate_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "user@example.org")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-qm", "init")
    return repo


def _gate_blobs(pmcid: str, paper_ver: str, exp_ver: str, claims_ver: str, contributor: str = "alice-bio") -> dict[str, bytes]:
    paper = (
        f'schema_version: "{paper_ver}"\npaper_id: "{pmcid}"\nkind: research\npmcid: "{pmcid}"\n'
        f'pmid: "12345678"\ndoi: "10.1234/fixture.2026"\ntitle: "Fixture paper"\nyear: 2026\n'
        f'access_status: "open_access_reuse"\nlicense: "CC-BY-4.0"\n'
        f'provenance:\n  contributor: "{contributor}"\n  agent: "test"\n  model: "test"\n'
    ).encode("utf-8")
    experiments = f'schema_version: "{exp_ver}"\nmodels: []\n'.encode("utf-8")
    claims = yaml.safe_dump(
        {
            "schema_version": claims_ver,
            "claims": [{"claim_id": f"{pmcid}.c01", "rests_on": "text", "locator": {"quote": "Fixture sentence."}}],
            "citations": [],
        },
        sort_keys=False,
    ).encode("utf-8")
    return {"paper.yaml": paper, "experiments.yaml": experiments, "claims.yaml": claims}


def _make_pr_remote(tmp_path: Path, repo: Path, pr_num: int, folder: str, blobs: dict[str, bytes]) -> tuple[Path, str, list[dict[str, Any]]]:
    bare = tmp_path / f"remote_{pr_num}.git"
    subprocess.run(["git", "clone", "--bare", "-q", str(repo), str(bare)], check=True)
    work = tmp_path / f"work_{pr_num}"
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True)
    _git(work, "config", "user.email", "user@example.org")
    _git(work, "config", "user.name", "PR Author")
    target = work / folder
    target.mkdir(parents=True, exist_ok=True)
    files = []
    for name, content in blobs.items():
        status = "modified" if (target / name).exists() else "added"
        (target / name).write_bytes(content)
        blob_sha = _git(work, "hash-object", "-w", str(target / name))
        files.append({"filename": f"{folder}/{name}", "status": status, "sha": blob_sha})
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", f"PR {pr_num}")
    head_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", "origin", f"HEAD:refs/pull/{pr_num}/head")
    return bare, head_sha, files


def _stub_stage_runner(_repo: Path, _cls: Any, raw_blobs: dict[str, bytes]) -> tuple[dict[str, Any], list[str]]:
    docs = {name[:-5]: yaml.safe_load(raw_blobs[name].decode("utf-8")) for name in gate.ENTRY_FILES}
    return {"docs": docs, "not_checked": False}, []


class _FakeGateAPI:
    repo = "owner/agents_for_biology"

    def __init__(self, pr: dict[str, Any], files: list[dict[str, Any]]) -> None:
        self._pr = pr
        self._files = files

    def get_pr(self, pr_number: int) -> dict[str, Any]:
        return self._pr

    def list_pr_files(self, pr_number: int) -> list[dict[str, Any]]:
        return self._files

    def list_issue_comments(self, pr_number: int) -> list[dict[str, Any]]:
        return []

    def get_pr_commits(self, pr_number: int) -> list[dict[str, Any]]:
        return []

    def list_recent_workflow_runs(
        self,
        *,
        actor: str,
        event: str,
        since_iso: str,
        per_page: int = 100,
    ) -> list[dict[str, Any]]:
        return []

    def list_recent_closed_prs(self, per_page: int = 100) -> list[dict[str, Any]]:
        return []


@pytest.mark.parametrize(
    ("versions", "expected_verdict", "expected_substr"),
    [
        (("0.4", "0.4", "0.4"), "merge", None),
        (("0.3", "0.3", "0.3"), "fail", "schema_version must be '0.4'"),
        (("0.4", "0.3", "0.4"), "fail", "mixed older/0.4"),
        (("0.4", "0.4", "0.3"), "fail", "mixed older/0.4"),
    ],
)
def test_ci_paper_gate_enforces_format_0_3_and_refuses_mixed_folders(
    tmp_path: Path, versions: tuple[str, str, str], expected_verdict: str, expected_substr: str | None
) -> None:
    repo = _init_gate_repo(tmp_path)
    pmcid = "PMC9876543"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    blobs = _gate_blobs(pmcid, *versions)
    bare, head_sha, files = _make_pr_remote(tmp_path, repo, 1, folder, blobs)
    pr = {
        "number": 1,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001},
        "changed_files": 3,
        "commits": 1,
        "body": f"Paper: {pmcid}\nBlocked: no\n",
    }
    out = gate.run_check(
        _FakeGateAPI(pr=pr, files=files),
        repo,
        1,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=str(bare),
        allow_local_remote=True,
        stage_runner=_stub_stage_runner,
    )
    assert out is not None and out["verdict"] == expected_verdict, out
    if expected_substr:
        reasons = gate.decode_summary(out["summary_b64"])["reasons"]
        assert any(expected_substr in r for r in reasons), reasons


# ------------------------------------------------------------------ 7. Round 2 security & site-export regressions


@pytest.mark.parametrize("fake_id", ["MONDO:9999999", "MONDO:0001734"])
def test_biological_claim_with_method_kind_refused_by_check_paper_and_gate(
    tmp_path: Path, reg: Registry, capsys: pytest.CaptureFixture[str], fake_id: str
) -> None:
    """Fable R1 finding #3: kind='method' must never pass in a biological claim (blocks unchecked IDs)."""
    docs = {
        n: yaml.safe_load((V03_ENTRY / f"{n}.yaml").read_text(encoding="utf-8"))
        for n in ("paper", "experiments", "claims")
    }
    docs["claims"]["claims"][0]["subject"] = {
        "kind": "method",
        "label": "fixture injected method",
        "id": fake_id,
    }
    errors = validate_entry_docs(docs, REPO_ROOT, reg=reg)
    assert errors and any("method" in e for e in errors), errors

    entry_dir = _write_docs(tmp_path / "papers" / "PMC0000" / "PMC0000003", docs)
    code = cli_main(["check-paper", str(entry_dir), "--text", str(V03_FIXTURE / "paper.txt"), "--json"])
    cli_out = json.loads(capsys.readouterr().out)
    assert code == 1 and cli_out["result"] == "refused"

    # Also prove ci_paper_gate fails when stage_runner runs paper_check_v02 on the staged blobs
    pmcid = "PMC0000003"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    repo = _init_gate_repo(tmp_path / f"gate_{fake_id.replace(':', '_')}")
    blobs = {f"{n}.yaml": (entry_dir / f"{n}.yaml").read_bytes() for n in ("paper", "experiments", "claims")}
    bare, head_sha, files = _make_pr_remote(tmp_path / f"pr_{fake_id.replace(':', '_')}", repo, 2, folder, blobs)

    def _real_format_stage(_repo: Path, _cls: Any, raw_blobs: dict[str, bytes]) -> tuple[dict[str, Any] | None, list[str]]:
        stage_dir = tmp_path / f"stage_{fake_id.replace(':', '_')}"
        stage_dir.mkdir(parents=True, exist_ok=True)
        for name, raw in raw_blobs.items():
            (stage_dir / name).write_bytes(raw)
        res = paper_check_v02.check_entry(stage_dir, text_file=V03_FIXTURE / "paper.txt", fetch=False)
        if res["result"] != "passed":
            return None, [e["message"] for e in res["errors"]]
        parsed = {n[:-5]: yaml.safe_load(raw_blobs[n].decode("utf-8")) for n in gate.ENTRY_FILES}
        return {"docs": parsed, "not_checked": False}, []

    pr = {
        "number": 2,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": {"login": "kan152_fixture", "id": 1002},
        "changed_files": 3,
        "commits": 1,
        "body": f"Paper: {pmcid}\n",
    }
    out = gate.run_check(
        _FakeGateAPI(pr=pr, files=files),
        repo,
        2,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=str(bare),
        allow_local_remote=True,
        stage_runner=_real_format_stage,
    )
    assert out is not None and out["verdict"] == "fail", out


def test_method_kind_refused_in_task_target_entity(reg: Registry) -> None:
    claim = _example_c()
    claim["task"]["target_entity"] = {"kind": "method", "label": "fixture nested method", "id": "MONDO:9999999"}
    docs = _base_v03_entry(claims=[claim])
    errors = validate_entry_docs(docs, REPO_ROOT, reg=reg)
    assert errors and any("target_entity" in e for e in errors), errors


def test_invalid_task_target_entity_id_refused_by_registry(reg: Registry) -> None:
    """Fable R1 mutant kill: task.target_entity.id must be validated against the registry."""
    claim = _example_c()
    claim["task"]["target_entity"] = {"kind": "disease", "label": "fixture disease A", "id": "MONDO:9999999"}
    docs = _base_v03_entry(claims=[claim])
    errors = validate_entry_docs(docs, REPO_ROOT, reg=reg)
    assert errors and any("task.target_entity.id" in e and "not in the registry" in e for e in errors), errors


def test_export_site_data_exports_v03_entries_with_zero_exclusions_and_counts_points(
    tmp_path: Path, reg: Registry
) -> None:
    """Fable R1 findings #2 and #4: export_site_data exports 0.3 entries with 0 exclusions and counts method points."""
    from a4b.compiler import compile_edge_views
    from a4b.imports import build_open_targets_tables

    papers_root = tmp_path / "papers"
    shutil.copytree(V03_ENTRY, papers_root / "PMC0000" / "PMC0000003")
    build_open_targets_tables(REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw", tmp_path / "tables")
    views_dir = tmp_path / "views"
    compile_edge_views(tmp_path / "tables", views_dir, combine=["open_core", "share_alike"])
    out_dir = tmp_path / "export"
    summary = site.export_site_data(["MONDO:0001734"], papers_root, views_dir, out_dir, reg=reg)
    assert summary["excluded_entries"] == [], summary
    index = json.loads((out_dir / "index.json").read_text(encoding="utf-8"))
    assert index["excluded_entries"] == []

    # claims_map has only the 13 biological claims (zero method claims)
    cmap = json.loads((out_dir / site.CLAIMS_MAP_FILE).read_text(encoding="utf-8"))
    assert cmap["counts"]["claims"] == 13

    # contributor_points counts 10 (paper) + 13 (bio) + 4 (method) = 27 points
    pts = json.loads((out_dir / site.POINTS_FILE).read_text(encoding="utf-8"))
    assert pts["counts"]["papers"] == 1
    assert pts["counts"]["claims"] == 17
    assert pts["counts"]["points"] == 27
