"""KAN-199 Stage-1 data.yaml and reproductions/*.yaml trusted gate tests & attack regressions."""

from __future__ import annotations

import io
import json
from pathlib import Path
import socket
import subprocess
import sys
from typing import Any
import zipfile

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import ci_paper_gate as gate  # noqa: E402
from a4b.data_tables import (  # noqa: E402
    DATA_SCHEMA_VERSION,
    canonical_json_sha256,
    ingest_table,
    reproduce_data_entry,
)

PMCID = "PMC9876543"
SHARD = PMCID[:7]
FOLDER = f"papers/{SHARD}/{PMCID}"
SHA_A = "a" * 40
SHA_B = "b" * 40
SYNTHETIC_FEATURE_MAP = {f"GENE{i}": f"MGI:{i:07d}" for i in range(1, 20)}
SUPPLEMENT_NAME = "TableS1.tsv"
SUPPLEMENT_TEXT = "gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1.42\t0.21\t1.2e-11\t4.5e-8\n"


def supplement_package(files: dict[str, bytes] | None = None) -> bytes:
    """A stand-in for the Europe PMC supplementary-files zip."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, raw in (files or {SUPPLEMENT_NAME: SUPPLEMENT_TEXT.encode("utf-8")}).items():
            zf.writestr(name, raw)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def data_auto_merge_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "DATA_AUTO_MERGE", True)
    monkeypatch.setattr(gate, "REPRODUCTION_AUTO_MERGE", True)


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo_with_main(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Test Bot")
    _git(root, "config", "user.email", "user@example.org")
    (root / "README.md").write_text("# test\n", encoding="utf-8")
    (root / "papers").mkdir(exist_ok=True)
    _git(root, "add", "README.md")
    _git(root, "commit", "-qm", "initial")
    return root


def _sample_core_blobs(
    *,
    pmcid: str = PMCID,
    contributor: str = "alice-bio",
    schema_version: str = "0.4",
    claim_id: str | None = None,
) -> dict[str, bytes]:
    cid = claim_id or f"{pmcid}.c001"
    paper = (
        f'schema_version: "{schema_version}"\n'
        f'paper_id: "{pmcid}"\n'
        f"kind: research\n"
        f'pmcid: "{pmcid}"\n'
        f'pmid: "12345678"\n'
        f'doi: "10.1234/example.2026"\n'
        f'title: "Synthetic fixture paper"\n'
        f"year: 2026\n"
        f'access_status: "open_access_reuse"\n'
        f'license: "CC-BY-4.0"\n'
        f"provenance:\n"
        f'  contributor: "{contributor}"\n'
        f'  agent: "test-agent"\n'
        f'  model: "test-model"\n'
    ).encode("utf-8")
    experiments = f'schema_version: "{schema_version}"\nmodels: []\n'.encode("utf-8")
    claims = yaml.safe_dump(
        {
            "schema_version": schema_version,
            "claims": [
                {
                    "claim_id": cid,
                    "rests_on": "text",
                    "locator": {"quote": "Synthetic grounded sentence in paper."},
                }
            ],
            "citations": [],
        },
        sort_keys=False,
    ).encode("utf-8")
    return {"paper.yaml": paper, "experiments.yaml": experiments, "claims.yaml": claims}


def _sample_data_bytes(
    tmp_path: Path,
    *,
    pmcid: str = PMCID,
    contributor: str = "bob-data",
    contributor_id: int = 2002,
    claim_id: str | None = None,
    tamper_output: bool = False,
) -> tuple[bytes, Path]:
    tsv_path = tmp_path / f"{pmcid}_TableS1.tsv"
    tsv_path.write_text(SUPPLEMENT_TEXT, encoding="utf-8")
    spec = {
        "table_id": "TableS1_DE",
        "context_id": "CTX_DEMO",
        "experiment_id": "EXP_DEMO_01",
        "taxon": "NCBITaxon:10090",
        "feature_namespace": "gene_symbol",
        "source": {
            "kind": "pmc_supplement",
            "source_uri": "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC9876543/supplementaryFiles",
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
            "se": "lfcSE",
            "p_value": "pvalue",
            "p_adjust": "padj",
            "author_hit_flag": None,
        },
        "row_filters": {"drop_blank_feature": True, "duplicate_feature_policy": "error"},
        "low_mapping_reason": None,
    }
    ce = None
    if claim_id:
        ce = [
            {
                "claim_id": claim_id,
                "link_type": "same_experiment",
                "variable_match": "exact",
                "context_match": "exact",
                "modality_match": "same",
                "feature_id": "MGI:0000001",
                "feature_label": "GENE1",
                "effect_metric": "log2FC",
                "effect_value": 1.42,
                "se": 0.21,
                "p_value": 1.2e-11,
                "p_adjust": 4.5e-8,
                "direction_agreement": "agrees",
                "source_row_index": 1,
            }
        ]
    tbl = ingest_table(spec, tsv_path, claim_evidence=ce, feature_map=SYNTHETIC_FEATURE_MAP)
    if tamper_output:
        tbl["output_fingerprint"]["sha256"] = "f" * 64
    doc = {
        "data_schema_version": DATA_SCHEMA_VERSION,
        "paper_id": pmcid,
        "a4b_version": "0.1.0",
        "registry_version": "2026-12-01",
        "environment": {"python": "3.13.1", "pandas": "2.2.3", "openpyxl": "3.1.5", "numpy": "2.1.3"},
        "provenance": {
            "contributor": contributor,
            "contributor_id": contributor_id,
            "agent": "test-agent",
            "model": "test-model",
            "submitted_at": "2026-12-05T14:20:00Z",
        },
        "skipped_method_performance_claims": 0,
        "tables": [tbl],
    }
    return yaml.safe_dump(doc, sort_keys=False).encode("utf-8"), tsv_path


def _sample_repro_bytes(
    data_bytes: bytes,
    tsv_path: Path,
    tmp_path: Path,
    *,
    contributor: str = "carol-repro",
    contributor_id: int = 3003,
    paper_id: str | None = None,
    force_mismatch: bool = False,
    raw_receipt_override: bool = False,
) -> bytes:
    data_doc = yaml.safe_load(data_bytes.decode("utf-8"))
    if force_mismatch or raw_receipt_override:
        tbl = data_doc["tables"][0]
        rec = {
            "data_schema_version": DATA_SCHEMA_VERSION,
            "paper_id": paper_id or data_doc["paper_id"],
            "a4b_version": data_doc["a4b_version"],
            "registry_version": data_doc["registry_version"],
            "provenance": {
                "contributor": contributor,
                "contributor_id": contributor_id,
                "agent": "test-agent",
                "model": "test-model",
                "reproduced_at": "2026-12-05T15:00:00Z",
            },
            "tables": [
                {
                    "table_id": tbl["table_id"],
                    "upstream_status": "matched",
                    "status": "mismatch" if force_mismatch else "match",
                    "input_sha256": tbl["input"]["sha256"],
                    "output_sha256": "0" * 64 if force_mismatch else tbl["output_fingerprint"]["sha256"],
                    "claim_evidence_sha256": tbl["output_fingerprint"]["claim_evidence_sha256"],
                    "top_unclaimed_sha256": tbl["output_fingerprint"]["top_unclaimed_sha256"],
                }
            ],
        }
        return yaml.safe_dump(rec, sort_keys=False).encode("utf-8")

    stage = tmp_path / f"repro_stage_{contributor}_{contributor_id}"
    stage.mkdir(parents=True, exist_ok=True)
    (stage / "data.yaml").write_bytes(data_bytes)
    rec, _ = reproduce_data_entry(
        stage,
        contributor=contributor,
        contributor_id=contributor_id,
        table_files={"TableS1_DE": tsv_path},
        feature_map=SYNTHETIC_FEATURE_MAP,
        repo_root=REPO_ROOT,
        write_receipt=False,
    )
    if paper_id is not None:
        rec["paper_id"] = paper_id
    return yaml.safe_dump(rec, sort_keys=False).encode("utf-8")


def _make_bare_pr_remote(
    tmp_path: Path,
    base_repo: Path,
    pr_number: int,
    files_to_write: dict[str, bytes],
    *,
    symlinks: dict[str, str] | None = None,
    executables: set[str] | None = None,
) -> tuple[str, str, dict[str, str]]:
    remote = tmp_path / f"remote_{pr_number}.git"
    work = tmp_path / f"work_{pr_number}"
    subprocess.run(["git", "clone", "-q", "--bare", str(base_repo), str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(base_repo), str(work)], check=True)
    _git(work, "config", "user.name", "Contributor")
    _git(work, "config", "user.email", "user@example.org")
    _git(work, "checkout", "-qb", f"pr-{pr_number}")
    for rel, content in files_to_write.items():
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        if executables and rel in executables:
            p.chmod(0o755)
    for rel, target in (symlinks or {}).items():
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() or p.is_symlink():
            p.unlink()
        p.symlink_to(target)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", f"PR {pr_number}")
    head_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", str(remote), f"HEAD:refs/pull/{pr_number}/head")
    blob_shas = {rel: _git(work, "rev-parse", f"HEAD:{rel}") for rel in list(files_to_write) + list(symlinks or {})}
    return str(remote), head_sha, blob_shas


class FakeGitHubAPI(gate.GitHubAPI):
    def __init__(
        self,
        repo: str = "Harlan144/Agents4Bio",
        pr: dict[str, Any] | None = None,
        files: list[dict[str, Any]] | None = None,
        comments: dict[int, dict[str, Any]] | None = None,
        commit_pulls: dict[str, list[dict[str, Any]]] | None = None,
        commits_by_sha: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(repo, token="fake-token")
        self.pr = dict(pr or {})
        if self.pr and "commits" not in self.pr:
            self.pr["commits"] = 1
        self.files = files or []
        self.comments_by_id = dict(comments or {})
        self.commit_pulls = dict(commit_pulls or {})
        self.commits_by_sha = dict(commits_by_sha or {})
        self.merged_calls: list[dict[str, Any]] = []
        self.dispatched_refs: list[str] = []

    def get_pr(self, pr_number: int) -> dict[str, Any]:
        return self.pr

    def list_pr_files(self, pr_number: int, max_files: int = gate.MAX_PR_FILES) -> list[dict[str, Any]]:
        return list(self.files)

    def get_comment(self, comment_id: int) -> dict[str, Any]:
        return self.comments_by_id[comment_id]

    def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
        return list(self.commit_pulls.get(commit_sha, []))

    def get_commit(self, commit_sha: str) -> dict[str, Any]:
        if commit_sha in self.commits_by_sha:
            return self.commits_by_sha[commit_sha]
        return {"sha": commit_sha, "parents": [], "files": list(self.files)}

    def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
        self.merged_calls.append({"pr": pr_number, "sha": sha, "title": title, "message": message})
        return {"merged": True, "sha": "f" * 40}

    def dispatch_pages(self, ref: str = "main") -> None:
        self.dispatched_refs.append(ref)

    def dispatch_trusted_verifications(self, ref: str = "main", inputs: dict[str, Any] | None = None) -> None:
        pass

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


def _fake_stage_with_data(repo_root: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]):
    docs: dict[str, Any] = {}
    repros: dict[str, Any] = {}
    for rel, raw in raw_blobs.items():
        doc = yaml.safe_load(raw.decode("utf-8"))
        if rel in gate.ENTRY_FILES:
            docs[rel[:-5]] = doc
        elif rel == "data.yaml":
            docs["data"] = doc
        elif rel.startswith("reproductions/"):
            repros[rel] = doc
    if repros:
        docs["reproductions"] = repros
    return {"docs": docs, "check_paper": {"result": "passed"}, "check_data": {"passed": True, "orphaned_claims": []}}, []


# ---------------------------------------------------------------------------
# 1. All 5 new PR classes end-to-end (check + merge)
# ---------------------------------------------------------------------------


def test_new_with_data_auto_merges_and_verifies_exact_paths(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    core = _sample_core_blobs(contributor="alice-bio")
    data_bytes, _ = _sample_data_bytes(tmp_path, contributor="alice-bio", contributor_id=1001)
    pr_blobs = {**core, "data.yaml": data_bytes}
    remote, head_sha, shas = _make_bare_pr_remote(tmp_path, repo, 10, {f"{FOLDER}/{k}": v for k, v in pr_blobs.items()})
    files = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas.items()]
    pr = {
        "number": 10, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 4, "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    api = FakeGitHubAPI(pr=pr, files=files)
    out = gate.run_check(
        api, repo, 10, "pull_request_target",
        expected_sha=head_sha, remote_url=remote, allow_local_remote=True, stage_runner=_fake_stage_with_data,
    )
    assert out is not None and out["verdict"] == "merge"
    assert gate.decode_summary(out["summary_b64"])["mode"] == "new_with_data"

    m_out = gate.run_merge(api, repo, 10, head_sha, "pull_request_target", remote_url=remote, allow_local_remote=True)
    assert m_out == {"merged": "true", "pages_dispatched": "true"}
    assert api.merged_calls[0]["title"] == f"Add paper and data {PMCID} (#10)"


@pytest.mark.parametrize("main_schema", ["0.2", "0.3"])
def test_data_add_on_v02_and_v03_paper_auto_merges_for_the_paper_contributor_only(
    tmp_path: Path, main_schema: str
) -> None:
    repo = _init_repo_with_main(tmp_path / f"repo_{main_schema}")
    core = _sample_core_blobs(contributor="alice-bio", schema_version=main_schema)
    (repo / FOLDER).mkdir(parents=True)
    for k, v in core.items():
        (repo / FOLDER / k).write_bytes(v)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"Add paper {PMCID} ({main_schema})")
    add_sha = _git(repo, "rev-parse", "HEAD")
    commit_pulls = {add_sha: [{
        "number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": add_sha,
        "user": {"login": "alice-bio", "id": 1001},
    }]}

    for pr_number, login, uid, expected in ((11, "bob-data", 2002, "flag"), (12, "alice-bio", 1001, "merge")):
        data_bytes, _ = _sample_data_bytes(tmp_path, contributor=login, contributor_id=uid)
        remote, head_sha, shas = _make_bare_pr_remote(tmp_path, repo, pr_number, {f"{FOLDER}/data.yaml": data_bytes})
        files = [{"filename": f"{FOLDER}/data.yaml", "status": "added", "sha": shas[f"{FOLDER}/data.yaml"]}]
        pr = {
            "number": pr_number, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head_sha},
            "user": {"login": login, "id": uid}, "changed_files": 1, "body": f"Paper: {PMCID}\n",
        }
        api = FakeGitHubAPI(pr=pr, files=files, commit_pulls=commit_pulls)
        out = gate.run_check(
            api, repo, pr_number, "pull_request_target",
            expected_sha=head_sha, remote_url=remote, allow_local_remote=True, stage_runner=_fake_stage_with_data,
        )
        assert out is not None and out["verdict"] == expected
        if expected == "flag":
            with pytest.raises(gate.GateError, match="only by the paper's contributor"):
                gate.run_merge(api, repo, pr_number, head_sha, "pull_request_target", remote_url=remote, allow_local_remote=True)
            continue
        assert gate.decode_summary(out["summary_b64"])["mode"] == "data_add"
        m_out = gate.run_merge(api, repo, pr_number, head_sha, "pull_request_target", remote_url=remote, allow_local_remote=True)
        assert m_out == {"merged": "true", "pages_dispatched": "true"}
        assert api.merged_calls[0]["title"] == f"Add data for {PMCID} (#{pr_number})"


def test_data_edit_own_suggestion_approval_and_takeover_resistance(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    core = _sample_core_blobs(contributor="alice-bio")
    (repo / FOLDER).mkdir(parents=True)
    for k, v in core.items():
        (repo / FOLDER / k).write_bytes(v)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"Add paper {PMCID}")
    paper_commit = _git(repo, "rev-parse", "HEAD")

    data_bytes, _ = _sample_data_bytes(tmp_path, contributor="bob-data", contributor_id=2002)
    (repo / FOLDER / "data.yaml").write_bytes(data_bytes)
    _git(repo, "add", f"{FOLDER}/data.yaml")
    _git(repo, "commit", "-qm", f"Add data {PMCID}")
    data_commit = _git(repo, "rev-parse", "HEAD")

    commit_pulls = {
        paper_commit: [{"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": paper_commit, "user": {"login": "alice-bio", "id": 1001}}],
        data_commit: [{"number": 2, "merged_at": "2026-12-04T01:00:00Z", "merge_commit_sha": data_commit, "user": {"login": "bob-data", "id": 2002}}],
    }

    # 1. Own edit by Bob (even after renaming GitHub login to bob-renamed, same user.id=2002) -> auto-merges
    bob_renamed_bytes, _ = _sample_data_bytes(tmp_path, contributor="bob-renamed", contributor_id=2002)
    r_own, sha_own, shas_own = _make_bare_pr_remote(tmp_path, repo, 20, {f"{FOLDER}/data.yaml": bob_renamed_bytes})
    files_own = [{"filename": f"{FOLDER}/data.yaml", "status": "modified", "sha": shas_own[f"{FOLDER}/data.yaml"]}]
    pr_own = {
        "number": 20, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_own},
        "user": {"login": "bob-renamed", "id": 2002}, "changed_files": 1, "body": f"Paper: {PMCID}\n",
    }
    api_own = FakeGitHubAPI(pr=pr_own, files=files_own, commit_pulls=commit_pulls)
    out_own = gate.run_check(
        api_own, repo, 20, "pull_request_target",
        expected_sha=sha_own, remote_url=r_own, allow_local_remote=True, stage_runner=_fake_stage_with_data,
    )
    assert out_own is not None and out_own["verdict"] == "merge"
    gate.run_merge(api_own, repo, 20, sha_own, "pull_request_target", remote_url=r_own, allow_local_remote=True)
    assert api_own.merged_calls[0]["title"] == f"Update data for {PMCID} (#20)"

    # 2. Login takeover attack: mallory acquires old login "bob-data" (different user.id 9999) -> CANNOT auto-merge!
    takeover_bytes, _ = _sample_data_bytes(tmp_path, contributor="bob-data", contributor_id=9999)
    r_tk, sha_tk, shas_tk = _make_bare_pr_remote(tmp_path, repo, 21, {f"{FOLDER}/data.yaml": takeover_bytes})
    files_tk = [{"filename": f"{FOLDER}/data.yaml", "status": "modified", "sha": shas_tk[f"{FOLDER}/data.yaml"]}]
    pr_tk = {
        "number": 21, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_tk},
        "user": {"login": "bob-data", "id": 9999}, "changed_files": 1, "body": f"Paper: {PMCID}\n",
    }
    api_tk = FakeGitHubAPI(pr=pr_tk, files=files_tk, commit_pulls=commit_pulls)
    out_tk = gate.run_check(
        api_tk, repo, 21, "pull_request_target",
        expected_sha=sha_tk, remote_url=r_tk, allow_local_remote=True, stage_runner=_fake_stage_with_data,
    )
    assert out_tk is not None and out_tk["verdict"] == "fail"
    with pytest.raises(gate.GateError, match="altered provenance"):
        gate.run_merge(api_tk, repo, 21, sha_tk, "pull_request_target", remote_url=r_tk, allow_local_remote=True)

    # 3. Third-party suggestion by Carol keeping Bob's provenance -> suggest; Alice CANNOT approve, Bob CAN!
    sug_bytes = data_bytes + b"# suggestion fix\n"
    r_sug, sha_sug, shas_sug = _make_bare_pr_remote(tmp_path, repo, 22, {f"{FOLDER}/data.yaml": sug_bytes})
    files_sug = [{"filename": f"{FOLDER}/data.yaml", "status": "modified", "sha": shas_sug[f"{FOLDER}/data.yaml"]}]
    pr_sug = {
        "number": 22, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_sug},
        "user": {"login": "carol-edit", "id": 3003}, "changed_files": 1, "body": f"Paper: {PMCID}\n",
    }
    api_sug = FakeGitHubAPI(pr=pr_sug, files=files_sug, commit_pulls=commit_pulls)
    out_sug = gate.run_check(
        api_sug, repo, 22, "pull_request_target",
        expected_sha=sha_sug, remote_url=r_sug, allow_local_remote=True, stage_runner=_fake_stage_with_data,
    )
    assert out_sug is not None and out_sug["verdict"] == "suggest"

    # Paper author Alice (1001) cannot approve Bob's data.yaml suggestion
    alice_comment = {
        701: {"id": 701, "user": {"login": "alice-bio", "id": 1001}, "body": f"a4b-approve {sha_sug}",
              "created_at": "2026-12-05T12:00:00Z", "updated_at": "2026-12-05T12:00:00Z"},
    }
    api_alice = FakeGitHubAPI(pr=pr_sug, files=files_sug, comments=alice_comment, commit_pulls=commit_pulls)
    assert gate.run_check(
        api_alice, repo, 22, "issue_comment", comment_id=701,
        remote_url=r_sug, allow_local_remote=True, stage_runner=_fake_stage_with_data,
    ) is None
    with pytest.raises(gate.GateError, match="neither data.yaml contributor nor owner"):
        gate.run_merge(
            api_alice, repo, 22, sha_sug, "issue_comment", comment_id=701,
            remote_url=r_sug, allow_local_remote=True,
        )

    # Data owner Bob (2002) CAN approve
    bob_comment = {
        702: {"id": 702, "user": {"login": "bob-renamed", "id": 2002}, "body": f"a4b-approve {sha_sug}",
              "created_at": "2026-12-05T12:00:00Z", "updated_at": "2026-12-05T12:00:00Z"},
    }
    api_bob = FakeGitHubAPI(pr=pr_sug, files=files_sug, comments=bob_comment, commit_pulls=commit_pulls)
    out_app = gate.run_check(
        api_bob, repo, 22, "issue_comment", comment_id=702,
        remote_url=r_sug, allow_local_remote=True, stage_runner=_fake_stage_with_data,
    )
    assert out_app is not None and out_app["verdict"] == "merge"
    gate.run_merge(
        api_bob, repo, 22, sha_sug, "issue_comment", comment_id=702,
        remote_url=r_sug, allow_local_remote=True,
    )
    assert "approved suggestion" in api_bob.merged_calls[0]["title"]


def test_replaceable_junk_routes_to_flag_and_never_auto_merges(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    core = _sample_core_blobs(contributor="alice-bio")
    (repo / FOLDER).mkdir(parents=True)
    for k, v in core.items():
        (repo / FOLDER / k).write_bytes(v)
    bad_data, tsv_path = _sample_data_bytes(tmp_path, contributor="bob-data", contributor_id=2002, tamper_output=True)
    (repo / FOLDER / "data.yaml").write_bytes(bad_data)
    (repo / FOLDER / "reproductions").mkdir()
    for login, uid in (("repro-1", 3001), ("repro-2", 3002)):
        (repo / FOLDER / "reproductions" / f"{login}.yaml").write_bytes(
            _sample_repro_bytes(bad_data, tsv_path, tmp_path, contributor=login, contributor_id=uid, force_mismatch=True)
        )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Add tampered data and 2 mismatch reproductions")
    data_commit = _git(repo, "rev-parse", "HEAD")

    commit_pulls = {
        data_commit: [{"number": 2, "merged_at": "2026-12-04T01:00:00Z", "merge_commit_sha": data_commit, "user": {"login": "bob-data", "id": 2002}}],
    }

    # Carol proposes a clean replacement data.yaml with Carol's provenance -> flag (needs-owner), NEVER merge
    clean_data, _ = _sample_data_bytes(tmp_path, contributor="carol-fix", contributor_id=4004)
    r_fix, sha_fix, shas_fix = _make_bare_pr_remote(tmp_path, repo, 25, {f"{FOLDER}/data.yaml": clean_data})
    files_fix = [{"filename": f"{FOLDER}/data.yaml", "status": "modified", "sha": shas_fix[f"{FOLDER}/data.yaml"]}]
    pr_fix = {
        "number": 25, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_fix},
        "user": {"login": "carol-fix", "id": 4004}, "changed_files": 1, "body": f"Paper: {PMCID}\n",
    }
    api_fix = FakeGitHubAPI(pr=pr_fix, files=files_fix, commit_pulls=commit_pulls)
    out = gate.run_check(
        api_fix, repo, 25, "pull_request_target",
        expected_sha=sha_fix, remote_url=r_fix, allow_local_remote=True, stage_runner=_fake_stage_with_data,
    )
    assert out is not None and out["verdict"] == "flag"
    assert any("has reproduction receipts" in r for r in gate.decode_summary(out["summary_b64"])["reasons"])

    with pytest.raises(gate.GateError, match="classification is 'flag'"):
        gate.run_merge(api_fix, repo, 25, sha_fix, "pull_request_target", remote_url=r_fix, allow_local_remote=True)


def test_reproduction_add_allows_paper_author_for_other_data_and_blocks_self_repro_and_dups(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    core = _sample_core_blobs(contributor="alice-bio")
    (repo / FOLDER).mkdir(parents=True)
    for k, v in core.items():
        (repo / FOLDER / k).write_bytes(v)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Add paper by Alice")

    data_bytes, tsv_path = _sample_data_bytes(tmp_path, contributor="bob-data", contributor_id=2002)
    (repo / FOLDER / "data.yaml").write_bytes(data_bytes)
    _git(repo, "add", f"{FOLDER}/data.yaml")
    _git(repo, "commit", "-qm", "Add data by Bob")
    data_commit = _git(repo, "rev-parse", "HEAD")

    commit_pulls = {
        data_commit: [{"number": 2, "merged_at": "2026-12-04T01:00:00Z", "merge_commit_sha": data_commit, "user": {"login": "bob-data", "id": 2002}}],
    }

    # 1. Paper author Alice (1001) CAN reproduce Bob's (2002) data.yaml!
    repro_alice = _sample_repro_bytes(data_bytes, tsv_path, tmp_path, contributor="alice-bio", contributor_id=1001)
    r_al, sha_al, shas_al = _make_bare_pr_remote(
        tmp_path, repo, 30, {f"{FOLDER}/reproductions/alice-bio.yaml": repro_alice}
    )
    files_al = [{"filename": f"{FOLDER}/reproductions/alice-bio.yaml", "status": "added", "sha": shas_al[f"{FOLDER}/reproductions/alice-bio.yaml"]}]
    pr_al = {
        "number": 30, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_al},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 1, "body": f"Paper: {PMCID}\n",
    }
    api_al = FakeGitHubAPI(pr=pr_al, files=files_al, commit_pulls=commit_pulls)
    out_al = gate.run_check(
        api_al, repo, 30, "pull_request_target",
        expected_sha=sha_al, remote_url=r_al, allow_local_remote=True, stage_runner=_fake_stage_with_data,
    )
    assert out_al is not None and out_al["verdict"] == "merge"
    gate.run_merge(api_al, repo, 30, sha_al, "pull_request_target", remote_url=r_al, allow_local_remote=True)
    assert len(api_al.merged_calls) == 1

    # Merge alice-bio.yaml onto main for subsequent duplicate-id checks
    (repo / FOLDER / "reproductions").mkdir()
    (repo / FOLDER / "reproductions" / "alice-bio.yaml").write_bytes(repro_alice)
    _git(repo, "add", f"{FOLDER}/reproductions/alice-bio.yaml")
    _git(repo, "commit", "-qm", "Merge alice repro")

    # 2. Self-reproduction via renamed login (same user.id=2002 as data_owner_id) refused in BOTH check and merge
    repro_self = _sample_repro_bytes(
        data_bytes, tsv_path, tmp_path, contributor="bob-sockpuppet", contributor_id=2002, raw_receipt_override=True
    )
    r_sf, sha_sf, shas_sf = _make_bare_pr_remote(
        tmp_path, repo, 31, {f"{FOLDER}/reproductions/bob-sockpuppet.yaml": repro_self}
    )
    files_sf = [{"filename": f"{FOLDER}/reproductions/bob-sockpuppet.yaml", "status": "added", "sha": shas_sf[f"{FOLDER}/reproductions/bob-sockpuppet.yaml"]}]
    pr_sf = {
        "number": 31, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_sf},
        "user": {"login": "bob-sockpuppet", "id": 2002}, "changed_files": 1, "body": f"Paper: {PMCID}\n",
    }
    api_sf = FakeGitHubAPI(pr=pr_sf, files=files_sf, commit_pulls=commit_pulls)
    out_sf = gate.run_check(
        api_sf, repo, 31, "pull_request_target",
        expected_sha=sha_sf, remote_url=r_sf, allow_local_remote=True, stage_runner=_fake_stage_with_data,
    )
    assert out_sf is not None and out_sf["verdict"] == "fail"
    assert any("self-reproduction" in r for r in gate.decode_summary(out_sf["summary_b64"])["reasons"])
    with pytest.raises(gate.GateError, match="self-reproduction"):
        gate.run_merge(api_sf, repo, 31, sha_sf, "pull_request_target", remote_url=r_sf, allow_local_remote=True)

    # 3. Renamed account double-reproducing (same user.id=1001 as existing alice-bio.yaml) refused in check & merge
    repro_dup = _sample_repro_bytes(data_bytes, tsv_path, tmp_path, contributor="alice-renamed", contributor_id=1001)
    r_dp, sha_dp, shas_dp = _make_bare_pr_remote(
        tmp_path, repo, 32, {f"{FOLDER}/reproductions/alice-renamed.yaml": repro_dup}
    )
    files_dp = [{"filename": f"{FOLDER}/reproductions/alice-renamed.yaml", "status": "added", "sha": shas_dp[f"{FOLDER}/reproductions/alice-renamed.yaml"]}]
    pr_dp = {
        "number": 32, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_dp},
        "user": {"login": "alice-renamed", "id": 1001}, "changed_files": 1, "body": f"Paper: {PMCID}\n",
    }
    api_dp = FakeGitHubAPI(pr=pr_dp, files=files_dp, commit_pulls=commit_pulls)
    out_dp = gate.run_check(
        api_dp, repo, 32, "pull_request_target",
        expected_sha=sha_dp, remote_url=r_dp, allow_local_remote=True, stage_runner=_fake_stage_with_data,
    )
    assert out_dp is not None and out_dp["verdict"] == "fail"
    assert any("duplicate" in r for r in gate.decode_summary(out_dp["summary_b64"])["reasons"])
    with pytest.raises(gate.GateError, match="duplicate contributor_id"):
        gate.run_merge(api_dp, repo, 32, sha_dp, "pull_request_target", remote_url=r_dp, allow_local_remote=True)


# ---------------------------------------------------------------------------
# 2. Path classification, tree modes, sizes, & hostile attack rejections
# ---------------------------------------------------------------------------


def _as_data_edit(repo: Path, entry: dict[str, Any]) -> gate.FileClassification:
    """The folder holds receipts, so classification flags a data edit; the blob checks are exercised on the data_edit form."""
    assert gate.classify_pr_files([entry], 1, repo).kind == "flag"
    return gate.FileClassification("data_edit", pmcid=PMCID, shard=SHARD, folder=FOLDER, files_by_name={"data.yaml": entry})


def test_reproduction_and_data_path_and_mode_attacks_refused(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    core = _sample_core_blobs(contributor="alice-bio")
    (repo / FOLDER).mkdir(parents=True)
    for k, v in core.items():
        (repo / FOLDER / k).write_bytes(v)
    data_bytes, tsv_path = _sample_data_bytes(tmp_path, contributor="bob-data", contributor_id=2002)
    (repo / FOLDER / "data.yaml").write_bytes(data_bytes)
    (repo / FOLDER / "reproductions").mkdir()
    r1 = _sample_repro_bytes(data_bytes, tsv_path, tmp_path, contributor="repro-1", contributor_id=3001)
    (repo / FOLDER / "reproductions" / "repro-1.yaml").write_bytes(r1)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "setup")

    # Uppercase reproduction filename refused
    assert gate.classify_pr_files(
        [{"filename": f"{FOLDER}/reproductions/Bob.yaml", "status": "added"}], 1, repo
    ).kind == "fail"
    # Case-collision refused
    assert gate.classify_pr_files(
        [{"filename": f"{FOLDER}/reproductions/Repro-1.yaml", "status": "added"}], 1, repo
    ).kind == "fail"
    # Modifying, removing, or renaming existing reproduction refused (fail, not flag!)
    for bad_status in ("modified", "removed", "renamed"):
        assert gate.classify_pr_files(
            [{"filename": f"{FOLDER}/reproductions/repro-1.yaml", "status": bad_status}], 1, repo
        ).kind == "fail"
    # Mixing data_add/data_edit with core edit refused
    assert gate.classify_pr_files(
        [
            {"filename": f"{FOLDER}/data.yaml", "status": "modified"},
            {"filename": f"{FOLDER}/claims.yaml", "status": "modified"},
        ],
        2,
        repo,
    ).kind == "fail"
    # .py file and nested dir refused
    assert gate.classify_pr_files(
        [{"filename": f"{FOLDER}/parse.py", "status": "added"}], 1, repo
    ).kind == "fail"
    assert gate.classify_pr_files(
        [{"filename": f"{FOLDER}/reproductions/sub/bob.yaml", "status": "added"}], 1, repo
    ).kind == "fail"

    # 4th reproduction file refused
    for i, login in enumerate(("repro-2", "repro-3"), start=3002):
        (repo / FOLDER / "reproductions" / f"{login}.yaml").write_bytes(
            _sample_repro_bytes(data_bytes, tsv_path, tmp_path, contributor=login, contributor_id=i)
        )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add 2 more repros")
    assert gate.classify_pr_files(
        [{"filename": f"{FOLDER}/reproductions/repro-4.yaml", "status": "added"}], 1, repo
    ).kind == "fail"

    # Symlink, executable bit, oversized data.yaml (>256 KB), oversized repro (>4 KB) refused by fetch_and_verify_blobs
    r_sym, sha_sym, shas_sym = _make_bare_pr_remote(
        tmp_path, repo, 40, {}, symlinks={f"{FOLDER}/data.yaml": "/etc/passwd"}
    )
    cls_edit = _as_data_edit(repo, {"filename": f"{FOLDER}/data.yaml", "status": "modified", "sha": shas_sym[f"{FOLDER}/data.yaml"]})
    got, probs = gate.fetch_and_verify_blobs(r_sym, 40, sha_sym, cls_edit, repo, allow_local_remote=True)
    assert got is None and any("100644" in p for p in probs)

    r_exe, sha_exe, shas_exe = _make_bare_pr_remote(
        tmp_path, repo, 41, {f"{FOLDER}/data.yaml": data_bytes + b"# exe\n"}, executables={f"{FOLDER}/data.yaml"}
    )
    cls_exe = _as_data_edit(repo, {"filename": f"{FOLDER}/data.yaml", "status": "modified", "sha": shas_exe[f"{FOLDER}/data.yaml"]})
    got, probs = gate.fetch_and_verify_blobs(r_exe, 41, sha_exe, cls_exe, repo, allow_local_remote=True)
    assert got is None and any("100644" in p for p in probs)

    r_big_d, sha_big_d, shas_big_d = _make_bare_pr_remote(
        tmp_path, repo, 42, {f"{FOLDER}/data.yaml": b"#" * (gate.MAX_DATA_YAML_BYTES + 1)}
    )
    cls_big_d = _as_data_edit(repo, {"filename": f"{FOLDER}/data.yaml", "status": "modified", "sha": shas_big_d[f"{FOLDER}/data.yaml"]})
    got, probs = gate.fetch_and_verify_blobs(r_big_d, 42, sha_big_d, cls_big_d, repo, allow_local_remote=True)
    assert got is None and any(str(gate.MAX_DATA_YAML_BYTES) in p for p in probs)

    # Remove 1 repro so classify allows repro-4, then test >4 KB repro blob refusal
    (repo / FOLDER / "reproductions" / "repro-3.yaml").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "drop repro-3")
    r_big_r, sha_big_r, shas_big_r = _make_bare_pr_remote(
        tmp_path, repo, 43, {f"{FOLDER}/reproductions/repro-4.yaml": b"#" * (gate.MAX_REPRO_YAML_BYTES + 1)}
    )
    cls_big_r = gate.classify_pr_files([{"filename": f"{FOLDER}/reproductions/repro-4.yaml", "status": "added", "sha": shas_big_r[f"{FOLDER}/reproductions/repro-4.yaml"]}], 1, repo)
    got, probs = gate.fetch_and_verify_blobs(r_big_r, 43, sha_big_r, cls_big_r, repo, allow_local_remote=True)
    assert got is None and any(str(gate.MAX_REPRO_YAML_BYTES) in p for p in probs)


def test_extract_data_provenance_stdlib_resists_spoofing() -> None:
    # Indented provenance inside tables (including column-0 sequence item `- table_id:`) is ignored
    tricky = (
        'data_schema_version: "0.1"\n'
        f'paper_id: "{PMCID}"\n'
        "tables:\n"
        "- table_id: T1\n"
        "  provenance:\n"
        '    contributor: "mallory"\n'
        "    contributor_id: 9999\n"
        "provenance:\n"
        '  contributor: "alice-bio" # real author\n'
        "  contributor_id: 1001\n"
        "environment:\n"
        "  contributor: ignored\n"
    )
    parsed = gate.extract_data_provenance_stdlib(tricky)
    assert parsed == {"paper_id": PMCID, "contributor": "alice-bio", "contributor_id": 1001}

    # Duplicate provenance blocks, duplicate keys, flow-style, boolean/quoted/zero contributor_id -> GateError
    bad_payloads = [
        f"paper_id: {PMCID}\nprovenance:\n  contributor: a\n  contributor_id: 1\nprovenance:\n  contributor: b\n  contributor_id: 2\n",
        f"paper_id: {PMCID}\nprovenance:\n  contributor: a\n  contributor: b\n  contributor_id: 1\n",
        f"paper_id: {PMCID}\nprovenance:\n  contributor: a\n  contributor_id: 1\n  contributor_id: 2\n",
        f"paper_id: {PMCID}\nprovenance: {{contributor: a, contributor_id: 1}}\n",
        f"paper_id: {PMCID}\nprovenance:\n  contributor: a\n  contributor_id: true\n",
        f"paper_id: {PMCID}\nprovenance:\n  contributor: a\n  contributor_id: 0\n",
        f"paper_id: {PMCID}\nprovenance:\n  contributor: a\n  contributor_id: 052\n",
        f'paper_id: {PMCID}\nprovenance:\n  contributor: a\n  contributor_id: "1001"\n',
        f"paper_id: {PMCID}\r\nprovenance:\n  contributor: a\n  contributor_id: 1\n",
        f'paper_id: {PMCID}\nnote: "hello\nprovenance:\n  contributor: evil\n  contributor_id: 999\n"\nprovenance:\n  contributor: real\n  contributor_id: 1001\n',
        f"paper_id: {PMCID}\nnote: 'hello\nprovenance:\n  contributor: evil\n  contributor_id: 999\n'\n",
        f"paper_id: {PMCID}\ntables: [\n  {{table_id: T1}}\n]\nprovenance:\n  contributor: a\n  contributor_id: 1\n",
    ]
    for bad in bad_payloads:
        with pytest.raises(gate.GateError):
            gate.extract_data_provenance_stdlib(bad)

    # Legitimate apostrophes inside unquoted plain scalar or single-quoted '' escapes still parse cleanly
    legit = (
        f"paper_id: {PMCID}\n"
        "low_mapping_reason: author's gene names are non-standard\n"
        "provenance:\n"
        "  contributor: 'alice-bio'\n"
        "  contributor_id: 1001\n"
    )
    assert gate.extract_data_provenance_stdlib(legit) == {
        "paper_id": PMCID,
        "contributor": "alice-bio",
        "contributor_id": 1001,
    }


def test_core_edit_orphaning_claim_routes_to_flag_and_post_merge_disallowed_file_fails(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    core = _sample_core_blobs(contributor="alice-bio", claim_id=f"{PMCID}.c001")
    (repo / FOLDER).mkdir(parents=True)
    for k, v in core.items():
        (repo / FOLDER / k).write_bytes(v)
    data_bytes, _ = _sample_data_bytes(
        tmp_path, contributor="bob-data", contributor_id=2002, claim_id=f"{PMCID}.c001"
    )
    (repo / FOLDER / "data.yaml").write_bytes(data_bytes)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add paper and data")
    add_sha = _git(repo, "rev-parse", "HEAD")
    commit_pulls = {
        add_sha: [{"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": add_sha, "user": {"login": "alice-bio", "id": 1001}}],
    }

    # Edit claims.yaml removing c001 -> stage_runner reports orphaned_claims -> verdict flag
    edited_claims = _sample_core_blobs(contributor="alice-bio", claim_id=f"{PMCID}.c999")["claims.yaml"]
    r_ed, sha_ed, shas_ed = _make_bare_pr_remote(tmp_path, repo, 50, {f"{FOLDER}/claims.yaml": edited_claims})
    files_ed = [{"filename": f"{FOLDER}/claims.yaml", "status": "modified", "sha": shas_ed[f"{FOLDER}/claims.yaml"]}]
    pr_ed = {
        "number": 50, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_ed},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 1, "body": f"Paper: {PMCID}\n",
    }

    def _stage_orphaned(r_root: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]):
        out, errs = _fake_stage_with_data(r_root, cls, raw_blobs)
        assert out is not None
        out["check_data"] = {
            "passed": True,
            "orphaned_claims": [{"table_id": "TableS1_DE", "claim_id": f"{PMCID}.c001", "status": "orphaned"}],
        }
        return out, errs

    out_ed = gate.run_check(
        FakeGitHubAPI(pr=pr_ed, files=files_ed, commit_pulls=commit_pulls),
        repo, 50, "pull_request_target",
        expected_sha=sha_ed, remote_url=r_ed, allow_local_remote=True, stage_runner=_stage_orphaned,
    )
    assert out_ed is not None and out_ed["verdict"] == "flag"
    assert any(f"{PMCID}.c001" in r for r in gate.decode_summary(out_ed["summary_b64"])["reasons"])

    # Post-merge diff check refuses data_add merge commit that secretly touched claims.yaml
    (repo / FOLDER / "data.yaml").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "drop data.yaml for data_add test")
    r_da, sha_da, shas_da = _make_bare_pr_remote(tmp_path, repo, 51, {f"{FOLDER}/data.yaml": data_bytes})
    files_da = [{"filename": f"{FOLDER}/data.yaml", "status": "added", "sha": shas_da[f"{FOLDER}/data.yaml"]}]
    pr_da = {
        "number": 51, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_da},
        "user": {"login": "bob-data", "id": 2002}, "changed_files": 1, "body": f"Paper: {PMCID}\n",
    }
    bad_merge_sha = "f" * 40
    api_bad_pm = FakeGitHubAPI(
        pr=pr_da,
        files=files_da,
        commit_pulls={add_sha: [{
            "number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": add_sha,
            "user": {"login": "bob-data", "id": 2002},
        }]},
        commits_by_sha={
            bad_merge_sha: {
                "sha": bad_merge_sha,
                "parents": [],
                "files": list(files_da) + [{"filename": f"{FOLDER}/claims.yaml", "status": "modified"}],
            }
        },
    )
    with pytest.raises(gate.GateError, match="post-merge diff check failed"):
        gate.run_merge(api_bad_pm, repo, 51, sha_da, "pull_request_target", remote_url=r_da, allow_local_remote=True)


def test_stage_and_check_entry_ordering_leak_counts_and_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify _stage_and_check_entry stages core before check-paper, passes --verify-sources by class, and scans exact PR paths."""
    from a4b.registry import Registry
    import a4b.normaliser as norm_mod
    import a4b.site as site_mod

    repo = _init_repo_with_main(tmp_path / "repo")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "check_path_leaks.py").write_text("# stub\n", encoding="utf-8")

    core = _sample_core_blobs(contributor="alice-bio")
    data_bytes, tsv_path = _sample_data_bytes(tmp_path, contributor="alice-bio", contributor_id=1001)
    repro_bytes = _sample_repro_bytes(data_bytes, tsv_path, tmp_path, contributor="bob-repro", contributor_id=2002)

    recorded_cmds: list[list[str]] = []
    data_present_during_check_paper: list[bool] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        joined = " ".join(cmd)
        if "check-paper" in cmd:
            data_present_during_check_paper.append((repo / FOLDER / "data.yaml").exists())
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "result": "passed",
                        "text_source": "fetched",
                        "identity": "checked against the article's own identifiers",
                        "licence": "checked against Europe PMC",
                        "errors": [],
                    }
                ),
                stderr="",
            )
        if "check-data" in cmd:
            if "NOT_CHECKED" in kwargs.get("cwd", "") or getattr(fake_run, "return_not_checked", False):
                return subprocess.CompletedProcess(
                    cmd,
                    2,
                    stdout=json.dumps({"passed": False, "not_checked": True, "reason": "EPMC 503"}),
                    stderr="",
                )
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"passed": True, "not_checked": False, "orphaned_claims": []}), stderr=""
            )
        if "check_path_leaks.py" in joined:
            n_files = sum(1 for tok in cmd if tok.endswith(".yaml"))
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"scanned_count": n_files, "skipped_count": 0, "hits": []}), stderr=""
            )
        raise AssertionError(f"unexpected subprocess command: {cmd}")

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls_, *a, **kw: object()))
    monkeypatch.setattr(norm_mod, "view_entry", lambda *a, **kw: {})
    monkeypatch.setattr(site_mod, "claims_map_input", lambda *a, **kw: ([], [], []))
    monkeypatch.setattr(site_mod, "claims_map", lambda *a, **kw: {})
    (repo / "imports" / "open_targets_open_core" / "MONDO_0001734").mkdir(parents=True)
    (repo / "imports" / "open_targets_open_core" / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")
    import a4b.compiler as compiler_mod

    monkeypatch.setattr(compiler_mod, "materialize_open_core_views", lambda *a, **kw: None)
    monkeypatch.setattr(site_mod, "export_site_data", lambda *a, **kw: None)
    monkeypatch.setattr(gate, "_run_site_build_dry_run", lambda *a, **kw: None)

    # 1. new_with_data -> check-paper (before data.yaml written) -> check-data --verify-sources -> path leaks (4 files)
    cls_nwd = gate.FileClassification(
        kind="new_with_data",
        pmcid=PMCID,
        shard=SHARD,
        folder=FOLDER,
        files_by_name={k: {"filename": f"{FOLDER}/{k}"} for k in (*gate.ENTRY_FILES, "data.yaml")},
    )
    out_nwd, errs_nwd = gate._stage_and_check_entry(repo, cls_nwd, {**core, "data.yaml": data_bytes})
    assert errs_nwd == [] and out_nwd is not None
    assert data_present_during_check_paper == [False]
    assert any("check-data" in c and "--verify-sources" in c for c in recorded_cmds)
    leak_cmd = next(c for c in recorded_cmds if any("check_path_leaks.py" in t for t in c))
    assert sum(1 for t in leak_cmd if t.endswith(".yaml")) == 4

    # 2. reproduction_add -> skips check-paper, runs check-data WITHOUT --verify-sources, scans 1 file
    recorded_cmds.clear()
    cls_rep = gate.FileClassification(
        kind="reproduction_add",
        pmcid=PMCID,
        shard=SHARD,
        folder=FOLDER,
        files_by_name={"reproductions/bob-repro.yaml": {"filename": f"{FOLDER}/reproductions/bob-repro.yaml"}},
    )
    out_rep, errs_rep = gate._stage_and_check_entry(
        repo, cls_rep, {**core, "data.yaml": data_bytes, "reproductions/bob-repro.yaml": repro_bytes}
    )
    assert errs_rep == [] and out_rep is not None
    assert not any("check-paper" in c for c in recorded_cmds)
    cd_cmd = next(c for c in recorded_cmds if "check-data" in c)
    assert "--verify-sources" not in cd_cmd
    leak_cmd_rep = next(c for c in recorded_cmds if any("check_path_leaks.py" in t for t in c))
    assert [Path(t).name for t in leak_cmd_rep if t.endswith(".yaml")] == ["bob-repro.yaml"]

    # 3. data_add with EPMC unavailable (exit 2 with not_checked=True JSON) -> returns not_checked=True
    recorded_cmds.clear()
    fake_run.return_not_checked = True  # type: ignore[attr-defined]
    cls_da = gate.FileClassification(
        kind="data_add",
        pmcid=PMCID,
        shard=SHARD,
        folder=FOLDER,
        files_by_name={"data.yaml": {"filename": f"{FOLDER}/data.yaml"}},
    )
    out_nc, errs_nc = gate._stage_and_check_entry(repo, cls_da, {**core, "data.yaml": data_bytes})
    assert out_nc is not None and out_nc.get("not_checked") is True
    assert any("not checked:" in e for e in errs_nc)

    # 4. Argparse exit code 2 without not_checked=True JSON MUST hard-fail, never retry as not_checked
    def fake_run_argparse_2(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "check-data" in cmd:
            return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="usage: a4b check-data: error: bad arg\n")
        return fake_run(cmd, **kwargs)

    monkeypatch.setattr(gate.subprocess, "run", fake_run_argparse_2)
    out_arg, errs_arg = gate._stage_and_check_entry(repo, cls_da, {**core, "data.yaml": data_bytes})
    assert out_arg is None
    assert errs_arg == ["check-data failed with exit code 2: usage: a4b check-data: error: bad arg"]


def test_extract_data_provenance_stdlib_round3_lexical_whitelist() -> None:
    """Verify Pass A1 lexical whitelist rejects all PyYAML differential vectors."""
    bad_payloads = [
        # !!str multiline tag bypass
        'notes: !!str "a\nprovenance:\n  contributor: evil\n  contributor_id: 999\n"\npaper_id: "PMC1"\nprovenance:\n  contributor: alice\n  contributor_id: 1\n',
        # Double-quoted backslash-escaped key
        'paper_id: "PMC1"\n"provenanc\\x65":\n  contributor: evil\n  contributor_id: 999\n',
        # Tab anywhere, Unicode line breaks, BOM, CR
        'paper_id: "PMC1"\nnotes: "a\tb"\nprovenance:\n  contributor: alice\n  contributor_id: 1\n',
        'paper_id: "PMC1"\u2028provenance:\n  contributor: alice\n  contributor_id: 1\n',
        '\ufeffpaper_id: "PMC1"\nprovenance:\n  contributor: alice\n  contributor_id: 1\n',
        'paper_id: "PMC1"\x85provenance:\n  contributor: alice\n  contributor_id: 1\n',
        # ? explicit key, anchors/aliases, %YAML directive
        '? paper_id\n: "PMC1"\nprovenance:\n  contributor: alice\n  contributor_id: 1\n',
        '%YAML 1.1\n---\npaper_id: "PMC1"\nprovenance:\n  contributor: alice\n  contributor_id: 1\n',
        'paper_id: &a "PMC1"\nprovenance:\n  contributor: *a\n  contributor_id: 1\n',
        # Indented ... or trailing content after ...
        'paper_id: "PMC1"\n  ...\nprovenance:\n  contributor: alice\n  contributor_id: 1\n',
        'paper_id: "PMC1"\n...\nprovenance:\n  contributor: alice\n  contributor_id: 1\n',
        # YAML 1.1 unquoted bool/null/date/number plain scalars
        'paper_id: "PMC1"\nprovenance:\n  contributor: yes\n  contributor_id: 1\n',
        'paper_id: "PMC1"\nprovenance:\n  contributor: on\n  contributor_id: 1\n',
        'paper_id: "PMC1"\nprovenance:\n  contributor: 2001-12-14\n  contributor_id: 1\n',
        # Round 4 B1 PoCs: --- {flow}, {flow} at col 0, and nested - - "unclosed
        '--- {paper_id: "PMC1", provenance: {contributor: victim, contributor_id: 1}, notes: "a\npaper_id: "PMC1"\nprovenance:\n  contributor: attacker\n  contributor_id: 99\nb"}\n',
        '{paper_id: "PMC1", notes: "a\nprovenance:\n  contributor: attacker\n  contributor_id: 99\nb"}\n',
        '- - "a\nprovenance:\n  contributor: attacker\n  contributor_id: 99\nb"\n',
        '...\n  # nothing bad\nprovenance:\n  contributor: attacker\n  contributor_id: 99\n',
        '--- unexpected_inline\npaper_id: "PMC1"\nprovenance:\n  contributor: alice\n  contributor_id: 1\n',
        # Round 4 R2: tab-separated YAML markers
        '---\t{paper_id: "PMC1", provenance: {contributor: victim, contributor_id: 1}, notes: "a\npaper_id: "PMC1"\nprovenance:\n  contributor: attacker\n  contributor_id: 99\nb"}\n',
        '...\t{paper_id: "PMC1"}\n',
        '-\t{paper_id: "PMC1", notes: "a\nprovenance:\n  contributor: attacker\n  contributor_id: 99\nb"}\n',
    ]
    for payload in bad_payloads:
        with pytest.raises(gate.GateError):
            gate.extract_data_provenance_stdlib(payload)

    # Nested `- - |` enters block scalar at indent 0 and ignores indented spoof keys
    nested_blk = gate.extract_data_provenance_stdlib(
        "- - |\n  provenance:\n    contributor: attacker\n    contributor_id: 99\n"
        'paper_id: "PMC1"\nprovenance:\n  contributor: alice\n  contributor_id: 1001\n'
    )
    assert nested_blk == {"paper_id": "PMC1", "contributor": "alice", "contributor_id": 1001}

    # Non-whitespace `#` is preserved (99#1 is not truncated to 99); spaces in quotes are preserved
    parsed_hash = gate.extract_data_provenance_stdlib(
        'paper_id: PMC1 # comment\nprovenance:\n  contributor: " alice "\n  contributor_id: 1001\n'
    )
    assert parsed_hash["contributor"] == " alice "
    assert parsed_hash["paper_id"] == "PMC1"
    with pytest.raises(gate.GateError):
        gate.extract_data_provenance_stdlib(
            'paper_id: PMC1\nprovenance:\n  contributor: alice\n  contributor_id: 99#1\n'
        )


def test_replaceable_junk_replacer_ownership_and_cross_check_and_repro_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Pass A2 F1 (main data.yaml owns data_edit), Pass A1 cross-check, H1-H4, and 4th-repro race guard."""
    repo = _init_repo_with_main(tmp_path / "repo")
    core = _sample_core_blobs(contributor="alice-paper")
    (repo / FOLDER).mkdir(parents=True)
    for k, v in core.items():
        (repo / FOLDER / k).write_bytes(v)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Add paper")

    # Junk author (1001) added initial data.yaml, later replaced on main by replacer Bob (2002)
    for dname in ("junk", "bob", "r4", "p1", "p2", "p3", "p4", "r4001", "r4002", "r4003"):
        (tmp_path / dname).mkdir(parents=True, exist_ok=True)
    junk_bytes, tsv_path = _sample_data_bytes(tmp_path / "junk", contributor="alice-junk", contributor_id=1001)
    (repo / FOLDER / "data.yaml").write_bytes(junk_bytes)
    _git(repo, "add", f"{FOLDER}/data.yaml")
    _git(repo, "commit", "-qm", "Junk data by 1001")
    init_commit = _git(repo, "rev-parse", "HEAD")

    bob_bytes, tsv_bob = _sample_data_bytes(tmp_path / "bob", contributor="bob-replacer", contributor_id=2002)
    (repo / FOLDER / "data.yaml").write_bytes(bob_bytes)
    _git(repo, "add", f"{FOLDER}/data.yaml")
    _git(repo, "commit", "-qm", "Owner-merged replacement by Bob 2002")

    # diff-filter=A still maps data.yaml creation commit to 1001!
    commit_pulls = {
        init_commit: [{"number": 5, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": init_commit, "user": {"login": "alice-junk", "id": 1001}}],
    }

    # 1. Junk author (1001) tries to overwrite Bob's replacement back to 1001 -> refused in BOTH check and merge!
    r_jk, sha_jk, shas_jk = _make_bare_pr_remote(tmp_path / "p1", repo, 50, {f"{FOLDER}/data.yaml": junk_bytes})
    files_jk = [{"filename": f"{FOLDER}/data.yaml", "status": "modified", "sha": shas_jk[f"{FOLDER}/data.yaml"]}]
    pr_jk = {
        "number": 50, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_jk},
        "user": {"login": "alice-junk", "id": 1001}, "changed_files": 1, "body": f"Paper: {PMCID}\n",
    }
    api_jk = FakeGitHubAPI(pr=pr_jk, files=files_jk, commit_pulls=commit_pulls)
    out_jk = gate.run_check(
        api_jk, repo, 50, "pull_request_target",
        expected_sha=sha_jk, remote_url=r_jk, allow_local_remote=True, stage_runner=_fake_stage_with_data,
    )
    assert out_jk is not None and out_jk["verdict"] == "fail"
    with pytest.raises(gate.GateError, match="altered provenance"):
        gate.run_merge(api_jk, repo, 50, sha_jk, "pull_request_target", remote_url=r_jk, allow_local_remote=True)

    # 2. Replacer Bob (2002) edits his own replacement data.yaml -> auto-merges cleanly!
    bob_v2_bytes = bob_bytes.decode("utf-8").replace("T1", "T1_v2").encode("utf-8")
    r_bb, sha_bb, shas_bb = _make_bare_pr_remote(tmp_path / "p2", repo, 51, {f"{FOLDER}/data.yaml": bob_v2_bytes})
    files_bb = [{"filename": f"{FOLDER}/data.yaml", "status": "modified", "sha": shas_bb[f"{FOLDER}/data.yaml"]}]
    pr_bb = {
        "number": 51, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_bb},
        "user": {"login": "bob-replacer", "id": 2002}, "changed_files": 1, "body": f"Paper: {PMCID}\n",
    }
    api_bb = FakeGitHubAPI(pr=pr_bb, files=files_bb, commit_pulls=commit_pulls)
    out_bb = gate.run_check(
        api_bb, repo, 51, "pull_request_target",
        expected_sha=sha_bb, remote_url=r_bb, allow_local_remote=True, stage_runner=_fake_stage_with_data,
    )
    assert out_bb is not None and out_bb["verdict"] == "merge"
    gate.run_merge(api_bb, repo, 51, sha_bb, "pull_request_target", remote_url=r_bb, allow_local_remote=True)
    assert len(api_bb.merged_calls) == 1

    # 3. Third-party suggestion keeping Bob's provenance: stale 1001 cannot approve; replacer 2002 CAN approve!
    r_sg, sha_sg, shas_sg = _make_bare_pr_remote(tmp_path / "p3", repo, 52, {f"{FOLDER}/data.yaml": bob_v2_bytes})
    files_sg = [{"filename": f"{FOLDER}/data.yaml", "status": "modified", "sha": shas_sg[f"{FOLDER}/data.yaml"]}]
    pr_sg = {
        "number": 52, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_sg},
        "user": {"login": "carol-helper", "id": 3003}, "changed_files": 1, "body": f"Paper: {PMCID}\n",
    }
    comments = {
        901: {
            "id": 901, "user": {"login": "alice-junk", "id": 1001}, "body": f"a4b-approve {sha_sg}",
            "created_at": "2026-12-04T12:00:00Z", "updated_at": "2026-12-04T12:00:00Z",
        },
        902: {
            "id": 902, "user": {"login": "bob-replacer", "id": 2002}, "body": f"a4b-approve {sha_sg}",
            "created_at": "2026-12-04T12:00:00Z", "updated_at": "2026-12-04T12:00:00Z",
        },
    }
    api_sg = FakeGitHubAPI(pr=pr_sg, files=files_sg, comments=comments, commit_pulls=commit_pulls)
    assert (
        gate.run_check(
            api_sg, repo, 52, "issue_comment", expected_sha=sha_sg, comment_id=901,
            remote_url=r_sg, allow_local_remote=True, stage_runner=_fake_stage_with_data,
        )
        is None
    )
    with pytest.raises(gate.GateError, match="neither data.yaml contributor nor owner"):
        gate.run_merge(
            api_sg, repo, 52, sha_sg, "issue_comment", comment_id=901,
            remote_url=r_sg, allow_local_remote=True,
        )
    out_ok = gate.run_check(
        api_sg, repo, 52, "issue_comment", expected_sha=sha_sg, comment_id=902,
        remote_url=r_sg, allow_local_remote=True, stage_runner=_fake_stage_with_data,
    )
    assert out_ok is not None and out_ok["verdict"] == "merge"
    gate.run_merge(
        api_sg, repo, 52, sha_sg, "issue_comment", comment_id=902,
        remote_url=r_sg, allow_local_remote=True,
    )

    # 4. Cross-check fails closed if stage_runner returns docs disagreeing with extract_data_provenance_stdlib
    def mismatch_stage(repo_root: Path, cls_in: Any, raw_blobs: dict[str, bytes]) -> tuple[dict[str, Any], list[str]]:
        out, errs = _fake_stage_with_data(repo_root, cls_in, raw_blobs)
        if out and "data" in out["docs"]:
            out["docs"]["data"] = {**out["docs"]["data"], "provenance": {"contributor": "spoof", "contributor_id": 9999}}
        return out, errs

    out_mm = gate.run_check(
        api_bb, repo, 51, "pull_request_target",
        expected_sha=sha_bb, remote_url=r_bb, allow_local_remote=True, stage_runner=mismatch_stage,
    )
    assert out_mm is not None and out_mm["verdict"] == "fail"
    assert any("mismatch" in r for r in gate.decode_summary(out_mm["summary_b64"])["reasons"])

    # 5. Concurrent 4th reproduction_add refused by fresh-main classify_pr_files inside run_merge
    (repo / FOLDER / "reproductions").mkdir()
    for i, login in enumerate(("rep-a", "rep-b", "rep-c"), start=4001):
        rb = _sample_repro_bytes(bob_bytes, tsv_bob, tmp_path / f"r{i}", contributor=login, contributor_id=i)
        (repo / FOLDER / "reproductions" / f"{login}.yaml").write_bytes(rb)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Three repros merged")
    rb4 = _sample_repro_bytes(bob_bytes, tsv_bob, tmp_path / "r4", contributor="rep-d", contributor_id=4004)
    r_r4, sha_r4, shas_r4 = _make_bare_pr_remote(
        tmp_path / "p4", repo, 53, {f"{FOLDER}/reproductions/rep-d.yaml": rb4}
    )
    files_r4 = [{"filename": f"{FOLDER}/reproductions/rep-d.yaml", "status": "added", "sha": shas_r4[f"{FOLDER}/reproductions/rep-d.yaml"]}]
    pr_r4 = {
        "number": 53, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_r4},
        "user": {"login": "rep-d", "id": 4004}, "changed_files": 1, "body": f"Paper: {PMCID}\n",
    }
    api_r4 = FakeGitHubAPI(pr=pr_r4, files=files_r4)
    with pytest.raises(gate.GateError, match="already has 3 files \\(cap 3\\)"):
        gate.run_merge(api_r4, repo, 53, sha_r4, "pull_request_target", remote_url=r_r4, allow_local_remote=True)


def test_soft_limits_and_stage_env_allowlist_for_check_data_and_leak_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify check_soft_limits fails loudly on missing docs and _stage_and_check_entry allowlists env for all subprocesses."""
    from a4b.registry import Registry
    import a4b.normaliser as norm_mod
    import a4b.site as site_mod

    repo = _init_repo_with_main(tmp_path / "repo")
    core = _sample_core_blobs(contributor="bob-replacer")
    data_bytes, _ = _sample_data_bytes(tmp_path, contributor="bob-replacer", contributor_id=2002)

    with pytest.raises(gate.GateError, match="missing parsed data.yaml"):
        gate.check_soft_limits(
            {"data.yaml": data_bytes},
            {},
            classification=gate.FileClassification("data_add", PMCID, SHARD, FOLDER, {}),
        )
    with pytest.raises(gate.GateError, match="missing parsed reproductions/rep.yaml"):
        gate.check_soft_limits(
            {},
            {"reproductions": {}},
            classification=gate.FileClassification(
                "reproduction_add", PMCID, SHARD, FOLDER, {"reproductions/rep.yaml": {"filename": f"{FOLDER}/reproductions/rep.yaml"}}
            ),
        )

    monkeypatch.setenv("ACTIONS_RUNTIME_TOKEN", "secret-runtime-tok")
    monkeypatch.setenv("GITHUB_TOKEN", "secret-gh-tok")
    seen_envs: list[tuple[str, dict[str, str]]] = []

    def env_recording_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs.get("env") is not None, f"subprocess called without explicit env: {cmd}"
        joined = " ".join(cmd)
        if "check-data" in cmd:
            seen_envs.append(("check-data", dict(kwargs["env"])))
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"passed": True, "not_checked": False}), stderr="")
        if "check_path_leaks.py" in joined:
            seen_envs.append(("check_path_leaks", dict(kwargs["env"])))
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"scanned_count": 1, "skipped_count": 0, "hits": []}), stderr="")
        raise AssertionError(cmd)

    monkeypatch.setattr(gate.subprocess, "run", env_recording_run)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls_, *a, **kw: object()))
    monkeypatch.setattr(norm_mod, "view_entry", lambda *a, **kw: {})
    monkeypatch.setattr(site_mod, "claims_map_input", lambda *a, **kw: ([], [], []))
    monkeypatch.setattr(site_mod, "claims_map", lambda *a, **kw: {})
    (repo / "imports" / "open_targets_open_core" / "MONDO_0001734").mkdir(parents=True)
    (repo / "imports" / "open_targets_open_core" / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")
    import a4b.compiler as compiler_mod

    monkeypatch.setattr(compiler_mod, "materialize_open_core_views", lambda *a, **kw: None)
    monkeypatch.setattr(site_mod, "export_site_data", lambda *a, **kw: None)
    monkeypatch.setattr(gate, "_run_site_build_dry_run", lambda *a, **kw: None)

    cls_valid = gate.FileClassification(
        kind="data_add", pmcid=PMCID, shard=SHARD, folder=FOLDER, files_by_name={"data.yaml": {"filename": f"{FOLDER}/data.yaml"}}
    )
    out_ok, errs_ok = gate._stage_and_check_entry(repo, cls_valid, {**core, "data.yaml": data_bytes})
    assert errs_ok == [] and out_ok is not None
    assert [name for name, _ in seen_envs] == ["check-data", "check_path_leaks"]
    for _, captured_env in seen_envs:
        assert "PATH" in captured_env
        assert "ACTIONS_RUNTIME_TOKEN" not in captured_env
        assert "GITHUB_TOKEN" not in captured_env

    cls_empty = gate.FileClassification(kind="data_add", pmcid=PMCID, shard=SHARD, folder=FOLDER, files_by_name={})
    with pytest.raises(gate.GateError, match="files_by_name is unexpectedly empty"):
        gate._stage_and_check_entry(repo, cls_empty, {**core, "data.yaml": data_bytes})
