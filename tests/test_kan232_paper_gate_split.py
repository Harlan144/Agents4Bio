"""KAN-232: verify modular split of scripts/ci_paper_gate.py preserves behavior, CLI, and stdlib isolation."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
GATE_SCRIPT = SCRIPTS_DIR / "ci_paper_gate.py"
PKG_DIR = SCRIPTS_DIR / "_paper_gate"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ci_paper_gate as gate  # noqa: E402


EXPECTED_SUBMODULES = ("common", "validation", "preflight", "check", "merge", "report")

EXPECTED_OWNERSHIP: dict[str, tuple[str, ...]] = {
    "_paper_gate.common": (
        "GateError",
        "GitHubHTTPError",
        "FileClassification",
        "GitHubAPI",
        "compute_body_hash",
        "validate_repo",
        "validate_sha",
        "validate_pmcid",
        "validate_login",
        "validate_nonneg_int",
        "validate_positive_int",
        "encode_summary",
        "decode_summary",
        "validate_output_token",
        "write_github_output",
        "_git",
        "_is_ghost_user",
        "_parse_iso_utc",
        "_sanitize_merge_detail",
    ),
    "_paper_gate.validation": (
        "scan_raw_bytes",
        "yaml_max_depth",
        "claims_content_sha256",
        "set_checked_claims",
        "classify_pr_files",
        "check_paper_yaml_line_lengths",
        "extract_paper_ids_regex",
        "extract_data_provenance_stdlib",
        "extract_review_identity_stdlib",
        "find_duplicate_ids_on_main",
        "parse_approval_comment",
        "check_body_rules",
        "check_soft_limits",
        "fetch_and_verify_blobs",
        "lookup_original_contributor_id",
        "count_receipts_by_id",
        "_review_main_side",
        "_review_amendment_count",
        "_amendment_main_side",
    ),
    "_paper_gate.preflight": (
        "run_preflight",
        "run_pushbound",
        "_comment_rate_exceeded",
        "_push_rate_exceeded",
        "_gates_ahead",
    ),
    "_paper_gate.check": (
        "run_check",
        "_stage_and_check_entry",
        "_load_web_build_module",
        "_run_site_build_dry_run",
        "_review_content_problems",
        "_amendment_content_problems",
    ),
    "_paper_gate.merge": (
        "refresh_main_checkout",
        "_verify_for_merge",
        "run_merge",
    ),
    "_paper_gate.report": (
        "render_sticky_comment",
        "run_queued_comment",
        "run_queue_job",
        "run_report",
    ),
}


def test_paper_gate_module_decomposition() -> None:
    assert (PKG_DIR / "__init__.py").is_file()
    for name in EXPECTED_SUBMODULES:
        assert (PKG_DIR / f"{name}.py").is_file(), f"missing scripts/_paper_gate/{name}.py"

    facade_lines = GATE_SCRIPT.read_text(encoding="utf-8").splitlines()
    assert len(facade_lines) < 600, f"scripts/ci_paper_gate.py should be a thin facade, got {len(facade_lines)} lines"

    for module_name, symbols in EXPECTED_OWNERSHIP.items():
        mod = importlib.import_module(module_name)
        for sym in symbols:
            facade_obj = getattr(gate, sym)
            submod_obj = getattr(mod, sym)
            assert facade_obj is submod_obj, f"{sym} on facade does not match {module_name}.{sym}"
            assert facade_obj.__module__ == module_name, f"{sym} expected in {module_name}, got {facade_obj.__module__}"

    assert gate.main.__module__ == "ci_paper_gate"


def test_facade_reexports_all_submodule_symbols_and_constants() -> None:
    required_constants = (
        "USER_AGENT",
        "MAX_FILE_BYTES",
        "MAX_CLAIMS",
        "MAX_CITATIONS",
        "MAX_STRING_CHARS",
        "MAX_FETCH_BLOB_BYTES",
        "MAX_DATA_YAML_BYTES",
        "MAX_REPRO_YAML_BYTES",
        "MAX_REPRODUCTION_FILES",
        "MAX_REVIEW_YAML_BYTES",
        "REVIEW_SLOTS",
        "REVIEW_MAX_FILES",
        "REVIEW_MAX_AMENDMENTS",
        "MERGE_RETRY_DEADLINE_S",
        "MAX_CONCURRENT_GATES_PER_AUTHOR",
        "DATA_AUTO_MERGE",
        "REPRODUCTION_AUTO_MERGE",
        "REVIEW_AUTO_MERGE",
        "SITE_EXPORT_TIMEOUT_S",
        "STICKY_MARKER",
        "QUEUED_MARKER",
        "QUEUED_LABEL",
        "QUEUED_BODY",
        "QUEUED_DONE_BODY",
        "ENTRY_FILES",
        "GATE_LABELS",
        "VALID_VERDICTS",
        "FORBIDDEN_EXTRA_CODEPOINTS",
        "FORBIDDEN_UNICODE_CATEGORIES",
    )
    for const in required_constants:
        assert hasattr(gate, const), f"missing constant {const} on ci_paper_gate"

    assert gate.USER_AGENT == "Python-urllib/3"
    common_mod = importlib.import_module("_paper_gate.common")
    assert gate.USER_AGENT is common_mod.USER_AGENT

    # Stdlib module attributes expected by existing test monkeypatches (e.g. gate.subprocess.run, gate.time).
    for mod_attr in ("subprocess", "time", "os", "sys", "json", "re"):
        assert hasattr(gate, mod_attr), f"missing module attribute {mod_attr} on ci_paper_gate"

    for name in EXPECTED_SUBMODULES:
        submod = importlib.import_module(f"_paper_gate.{name}")
        for sym, obj in vars(submod).items():
            if sym.startswith("__") and sym.endswith("__"):
                continue
            if getattr(obj, "__module__", None) == submod.__name__:
                assert hasattr(gate, sym), f"facade missing {submod.__name__}.{sym}"
                assert getattr(gate, sym) is obj, f"facade {sym} is not identical to {submod.__name__}.{sym}"


def test_facade_monkeypatch_propagates_to_submodules_and_restores(monkeypatch: pytest.MonkeyPatch) -> None:
    common = importlib.import_module("_paper_gate.common")
    validation = importlib.import_module("_paper_gate.validation")
    merge = importlib.import_module("_paper_gate.merge")
    check = importlib.import_module("_paper_gate.check")

    orig_data_auto = gate.DATA_AUTO_MERGE
    orig_verify = gate._verify_for_merge
    orig_time = gate.time
    orig_timeout = gate.SITE_EXPORT_TIMEOUT_S

    sentinel_verify = lambda *a, **kw: None  # noqa: E731
    sentinel_time = SimpleNamespace(sleep=lambda _s: None, monotonic=lambda: 0.0)

    with monkeypatch.context() as m:
        m.setattr(gate, "DATA_AUTO_MERGE", not orig_data_auto)
        m.setattr(gate, "_verify_for_merge", sentinel_verify)
        m.setattr(gate, "time", sentinel_time)
        m.setattr(gate, "SITE_EXPORT_TIMEOUT_S", 0.25)

        assert common.DATA_AUTO_MERGE is (not orig_data_auto)
        assert validation.DATA_AUTO_MERGE is (not orig_data_auto)
        assert merge._verify_for_merge is sentinel_verify
        assert merge.time is sentinel_time
        assert check.SITE_EXPORT_TIMEOUT_S == 0.25

    assert gate.DATA_AUTO_MERGE is orig_data_auto
    assert common.DATA_AUTO_MERGE is orig_data_auto
    assert validation.DATA_AUTO_MERGE is orig_data_auto
    assert gate._verify_for_merge is orig_verify
    assert merge._verify_for_merge is orig_verify
    assert gate.time is orig_time
    assert merge.time is orig_time
    assert gate.SITE_EXPORT_TIMEOUT_S == orig_timeout
    assert check.SITE_EXPORT_TIMEOUT_S == orig_timeout

    with monkeypatch.context() as m:
        m.delattr(gate, "MERGE_RETRY_DEADLINE_S")
        assert not hasattr(gate, "MERGE_RETRY_DEADLINE_S")
        assert not hasattr(merge, "MERGE_RETRY_DEADLINE_S")
    assert merge.MERGE_RETRY_DEADLINE_S == gate.MERGE_RETRY_DEADLINE_S


@pytest.mark.parametrize(
    ("subcmd", "expected_flags"),
    [
        ("preflight", ("--repo", "--pr", "--comment-id", "--github-output")),
        ("pushbound", ("--repo", "--actor", "--author-id", "--queued", "--github-output")),
        ("queue", ("--repo", "--pr", "--refused", "--comments")),
        ("check", ("--repo", "--pr", "--event", "--expected-sha", "--comment-id", "--repo-root", "--github-output")),
        ("merge", ("--repo", "--pr", "--checked-sha", "--event", "--refresh-main", "--checked-claims", "--github-output")),
        ("report", ("--repo", "--pr", "--verdict", "--checked-sha", "--pmcid", "--summary-b64", "--merge-result")),
    ],
)
def test_python_isolated_mode_cli_help_for_all_subcommands(subcmd: str, expected_flags: tuple[str, ...]) -> None:
    clean_env = {"PATH": os.environ.get("PATH", "")}
    proc = subprocess.run(
        [sys.executable, "-I", str(GATE_SCRIPT), subcmd, "--help"],
        capture_output=True,
        text=True,
        env=clean_env,
        cwd=str(REPO_ROOT),
        timeout=30,
    )
    assert proc.returncode == 0, f"{subcmd} --help failed: {proc.stderr}"
    for flag in expected_flags:
        assert flag in proc.stdout, f"missing flag {flag!r} in `{subcmd} --help`"


def test_scripts_dir_appended_not_ahead_of_stdlib_under_isolated_mode(tmp_path: Path) -> None:
    """Under `python -I` from repo root or an external cwd, scripts/ must be appended after stdlib."""
    probe = (
        "import importlib.util, json, pathlib, sys; "
        f"gate_path = pathlib.Path({str(GATE_SCRIPT)!r}).resolve(); "
        "before = list(sys.path); "
        "spec = importlib.util.spec_from_file_location('ci_paper_gate', gate_path); "
        "mod = importlib.util.module_from_spec(spec); "
        "sys.modules['ci_paper_gate'] = mod; "
        "spec.loader.exec_module(mod); "
        "scripts_dir = str(gate_path.parent); "
        "idx = sys.path.index(scripts_dir); "
        "assert sys.path[:len(before)] == before, (before, sys.path); "
        "assert idx == len(sys.path) - 1 and idx > 0, (idx, sys.path); "
        "assert mod._common.__name__ == '_paper_gate.common'; "
        "print(json.dumps({'idx': idx, 'total': len(sys.path)}))"
    )
    clean_env = {"PATH": os.environ.get("PATH", "")}
    interpreters = [sys.executable]
    sys_py3 = Path("/usr/bin/python3")
    if sys_py3.is_file() and str(sys_py3.resolve()) != str(Path(sys.executable).resolve()):
        interpreters.append(str(sys_py3))
    for interp in interpreters:
        for cwd in (REPO_ROOT, tmp_path):
            proc = subprocess.run(
                [interp, "-I", "-c", probe],
                capture_output=True,
                text=True,
                env=clean_env,
                cwd=str(cwd),
                timeout=30,
            )
            assert proc.returncode == 0, f"{interp} -I (cwd={cwd}) failed:\n{proc.stderr}"
            info = json.loads(proc.stdout.strip())
            assert info["idx"] == info["total"] - 1 and info["idx"] > 0

            help_proc = subprocess.run(
                [interp, "-I", str(GATE_SCRIPT), "preflight", "--help"],
                capture_output=True,
                text=True,
                env=clean_env,
                cwd=str(cwd),
                timeout=30,
            )
            assert help_proc.returncode == 0, f"{interp} -I preflight --help (cwd={cwd}) failed:\n{help_proc.stderr}"


def test_scripts_directory_does_not_shadow_stdlib_modules() -> None:
    """No top-level file or directory in scripts/ may shadow a Python stdlib or builtin module name."""
    stdlib_names = set(sys.stdlib_module_names) | set(sys.builtin_module_names)
    collisions: list[str] = []
    for entry in sorted(SCRIPTS_DIR.iterdir()):
        if entry.name == "__pycache__" or entry.name.startswith("."):
            continue
        if entry.is_dir():
            mod_name = entry.name
        elif entry.suffix == ".py":
            mod_name = entry.stem
        else:
            continue
        if mod_name in stdlib_names:
            collisions.append(f"{entry.name} shadows stdlib module {mod_name!r}")
    assert not collisions, "scripts/ stdlib name collisions: " + ", ".join(collisions)


def test_stdlib_only_import_isolation_for_preflight_pushbound_merge_report_queue() -> None:
    """Import ci_paper_gate and run preflight, pushbound, merge, report, and queue under `python -I` with non-stdlib blocked."""
    probe = r"""
import email.message
import importlib
import importlib.abc
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import urllib.request
import urllib.response

STDLIB = set(sys.stdlib_module_names) | set(sys.builtin_module_names)
ALLOWED_LOCAL = {"ci_paper_gate", "_paper_gate"}


class _BlockNonStdlib(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        top = fullname.split(".", 1)[0]
        if top in STDLIB or top in ALLOWED_LOCAL:
            return None
        raise ImportError(f"blocked non-stdlib import: {fullname}")


sys.meta_path.insert(0, _BlockNonStdlib())

# Verify blocker actually rejects third-party packages.
for blocked in ("yaml", "a4b", "pytest"):
    try:
        importlib.import_module(blocked)
    except ImportError:
        pass
    else:
        raise AssertionError(f"blocker failed to reject {blocked}")

gate_path = Path("scripts/ci_paper_gate.py").resolve()
spec = importlib.util.spec_from_file_location("ci_paper_gate", gate_path)
mod = importlib.util.module_from_spec(spec)
sys.modules["ci_paper_gate"] = mod
spec.loader.exec_module(mod)

# Verify GitHubAPI sends generic User-Agent without third-party imports.
captured_uas = []


def _fake_urlopen(req, timeout=None):
    captured_uas.append(req.get_header("User-agent"))
    headers = email.message.Message()
    resp = urllib.response.addinfourl(io.BytesIO(b"[]"), headers, req.full_url, 200)
    resp.msg = "OK"
    return resp


orig_urlopen = urllib.request.urlopen
urllib.request.urlopen = _fake_urlopen
try:
    st, parsed = mod.GitHubAPI("owner/repo", token="tok").request("GET", "/repos/owner/repo/pulls")
    assert st == 200 and parsed == []
finally:
    urllib.request.urlopen = orig_urlopen
assert captured_uas == ["Python-urllib/3"], captured_uas


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


with tempfile.TemporaryDirectory(prefix="k232_stdlib_") as tmp_str:
    tmp = Path(tmp_str)
    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "user@example.org")
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial")

    # Create a PR branch adding a valid paper folder and expose refs/pull/7/head on a local remote.
    _git(repo, "checkout", "-b", "pr-7")
    folder = repo / "papers" / "PMC9999" / "PMC9999123"
    folder.mkdir(parents=True)
    (folder / "paper.yaml").write_text(
        "schema_version: '0.4'\n"
        "paper_id: PMC9999123\n"
        "pmcid: PMC9999123\n"
        "pmid: '9999123'\n"
        "doi: 10.1000/test.9999123\n"
        "access_status: open_access_reuse\n"
        "provenance:\n"
        "  contributor: owner\n",
        encoding="utf-8",
    )
    (folder / "experiments.yaml").write_text("schema_version: '0.4'\nexperiments: []\n", encoding="utf-8")
    (folder / "claims.yaml").write_text("schema_version: '0.4'\nclaims: []\n", encoding="utf-8")
    _git(repo, "add", "papers")
    _git(repo, "commit", "-m", "add PMC9999123")
    head_sha = _git(repo, "rev-parse", "HEAD")
    blob_shas = {
        name: _git(repo, "rev-parse", f"HEAD:papers/PMC9999/PMC9999123/{name}")
        for name in ("paper.yaml", "experiments.yaml", "claims.yaml")
    }
    _git(repo, "update-ref", "refs/pull/7/head", head_sha)
    _git(repo, "checkout", "main")

    pr_files = [
        {"filename": f"papers/PMC9999/PMC9999123/{name}", "status": "added", "sha": blob_shas[name]}
        for name in ("paper.yaml", "experiments.yaml", "claims.yaml")
    ]
    merge_sha = "c" * 40
    main_sha = _git(repo, "rev-parse", "HEAD")

    class _FakeAPI:
        def __init__(self, repo_name="owner/repo", token=None):
            self.repo = repo_name
            self.token = token
            self.merged_calls = []
            self.dispatched_pages = []
            self.dispatched_tv = []
            self.dispatched_sweep = []
            self.added_labels = []
            self.created_comments = []

        def get_pr(self, pr_number):
            return {
                "state": "open",
                "draft": False,
                "base": {"ref": "main"},
                "head": {"sha": head_sha},
                "user": {"id": 1, "login": "owner", "type": "User"},
                "commits": 1,
                "changed_files": 3,
                "body": "Paper: PMC9999123\nBlocked: none\n",
                "comments": 0,
            }

        def list_pr_files(self, pr_number, max_files=3000):
            return list(pr_files)

        def get_comment(self, comment_id):
            return {
                "id": comment_id,
                "body": f"a4b-approve {head_sha}",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "author_association": "OWNER",
                "user": {"id": 1, "login": "owner", "type": "User"},
            }

        def merge_pr(self, pr_number, sha, title, message):
            self.merged_calls.append((pr_number, sha, title))
            return {"merged": True, "sha": merge_sha}

        def get_commit(self, commit_sha):
            assert commit_sha == merge_sha
            return {
                "sha": merge_sha,
                "parents": [{"sha": main_sha}],
                "files": [{"filename": f["filename"]} for f in pr_files],
            }

        def dispatch_pages(self, ref="main"):
            self.dispatched_pages.append(ref)

        def dispatch_trusted_verifications(self, ref="main", inputs=None):
            self.dispatched_tv.append((ref, inputs))

        def dispatch_sweep(self, ref="main"):
            self.dispatched_sweep.append(ref)

        def list_issue_labels(self, pr_number):
            return []

        def add_labels(self, pr_number, labels):
            self.added_labels.extend(labels)

        def remove_label(self, pr_number, label):
            pass

        def list_issue_comments(self, pr_number, total=None):
            return []

        def create_comment(self, pr_number, body):
            self.created_comments.append(body)
            return {"id": 99}

    api = _FakeAPI()
    assert mod.run_preflight(api, 7, 101) is True
    assert mod.run_pushbound(api, "owner", author_id=1) is True
    merge_out = mod.run_merge(
        api,
        repo,
        7,
        head_sha,
        "pull_request_target",
        remote_url=str(repo),
        allow_local_remote=True,
        refresh_main=False,
    )
    assert merge_out == {"merged": "true", "pages_dispatched": "true"}, merge_out
    assert len(api.merged_calls) == 1
    assert api.dispatched_pages == ["main"]
    assert api.dispatched_tv == [("main", {"paper_ids": "PMC9999123", "reconcile": "true"})]

    assert mod.run_queue_job(api, 7, refused=False, comments_total=0) is True
    assert api.dispatched_sweep == ["main"]
    summary_b64 = mod.encode_summary({"verdict": "merge", "mode": "new", "pmcid": "PMC9999123", "reasons": []})
    mod.run_report(api, 7, "merge", head_sha, "PMC9999123", summary_b64, merge_result="success", pages_dispatched="true")
    assert any("Paper gate passed and merged" in body for body in api.created_comments)
    assert "checked" in api.added_labels

    # Also exercise main() under -I with stdlib-only isolation for preflight, pushbound, queue, and report.
    cli_api = _FakeAPI()
    mod.GitHubAPI = lambda repo_name, token=None: cli_api
    pre_out = tmp / "pre.out"
    pb_out = tmp / "pb.out"
    assert mod.main(["preflight", "--repo", "owner/repo", "--pr", "7", "--comment-id", "101", "--github-output", str(pre_out)]) == 0
    assert pre_out.read_text(encoding="utf-8") == "proceed=true\n"
    assert mod.main(["pushbound", "--repo", "owner/repo", "--actor", "owner", "--author-id", "1", "--queued", "false", "--github-output", str(pb_out)]) == 0
    assert pb_out.read_text(encoding="utf-8") == "proceed=true\nskip_queue=false\n"
    assert mod.main(["queue", "--repo", "owner/repo", "--pr", "7", "--refused", "false", "--comments", "0"]) == 0
    assert mod.main(["report", "--repo", "owner/repo", "--pr", "7", "--verdict", "merge", "--checked-sha", head_sha, "--pmcid", "PMC9999123", "--summary-b64", summary_b64, "--merge-result", "success", "--pages-dispatched", "true"]) == 0
print("STDLIB_ISOLATION_OK")
"""
    clean_env = {"PATH": os.environ.get("PATH", "")}
    proc = subprocess.run(
        [sys.executable, "-I", "-c", probe],
        capture_output=True,
        text=True,
        env=clean_env,
        cwd=str(REPO_ROOT),
        timeout=60,
    )
    assert proc.returncode == 0, f"stdlib isolation probe failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "STDLIB_ISOLATION_OK" in proc.stdout


def test_cli_parity_preflight_pushbound_queue_report_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = "b" * 40
    calls: list[tuple[str, Any]] = []

    class _StubAPI:
        def __init__(self, repo: str, token: str | None = None) -> None:
            self.repo = repo
            self.token = token

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            return {"state": "open", "draft": False, "head": {"sha": sha}, "comments": 0}

        def get_comment(self, comment_id: int) -> dict[str, Any]:
            return {
                "id": comment_id,
                "body": f"a4b-approve {sha}",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "author_association": "OWNER",
                "user": {"id": 1, "login": "owner", "type": "User"},
            }

        def list_recent_workflow_runs(self, **_kw: Any) -> list[dict[str, Any]]:
            return [{"id": i, "status": "in_progress", "created_at": "2099-01-01T00:00:00Z"} for i in range(5)]

        def list_recent_dispatch_runs(self, **_kw: Any) -> list[dict[str, Any]]:
            return []

        def list_issue_labels(self, pr_number: int) -> list[str]:
            return [gate.QUEUED_LABEL]

        def add_labels(self, pr_number: int, labels: list[str]) -> None:
            calls.append(("add_labels", labels))

        def remove_label(self, pr_number: int, label: str) -> None:
            calls.append(("remove_label", label))

        def list_issue_comments(self, pr_number: int, total: int | None = None) -> list[dict[str, Any]]:
            return []

        def create_comment(self, pr_number: int, body: str) -> dict[str, Any]:
            calls.append(("create_comment", body))
            return {"id": 42}

        def dispatch_sweep(self, ref: str = "main") -> None:
            calls.append(("dispatch_sweep", ref))

    monkeypatch.setattr(gate, "GitHubAPI", _StubAPI)

    pre_out = tmp_path / "preflight.out"
    assert gate.main(["preflight", "--repo", "owner/repo", "--pr", "12", "--comment-id", "9", "--github-output", str(pre_out)]) == 0
    assert pre_out.read_text(encoding="utf-8") == "proceed=true\n"

    pb_out = tmp_path / "pushbound.out"
    assert gate.main(["pushbound", "--repo", "owner/repo", "--actor", "alice", "--author-id", "77", "--queued", "true", "--github-output", str(pb_out)]) == 0
    assert pb_out.read_text(encoding="utf-8") == "proceed=false\nskip_queue=true\n"

    assert gate.main(["queue", "--repo", "owner/repo", "--pr", "12", "--refused", "true", "--comments", "0"]) == 0
    assert ("add_labels", [gate.QUEUED_LABEL]) in calls
    assert ("dispatch_sweep", "main") in calls

    summary_b64 = gate.encode_summary({"verdict": "flag", "mode": "new", "pmcid": "PMC7654321", "reasons": ["test"]})
    assert (
        gate.main(
            [
                "report",
                "--repo",
                "owner/repo",
                "--pr",
                "12",
                "--verdict",
                "flag",
                "--checked-sha",
                sha,
                "--pmcid",
                "PMC7654321",
                "--summary-b64",
                summary_b64,
            ]
        )
        == 0
    )
    assert ("add_labels", ["needs-owner"]) in calls
    assert ("remove_label", gate.QUEUED_LABEL) in calls
    assert any(kind == "create_comment" and gate.STICKY_MARKER in str(val) for kind, val in calls)


def test_load_web_build_module_resolves_repo_root_from_submodule(tmp_path: Path) -> None:
    build_mod, build_root = gate._load_web_build_module(tmp_path)
    assert build_root == REPO_ROOT
    assert callable(getattr(build_mod, "build_first_slice", None))
