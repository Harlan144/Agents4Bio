import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
GUARD = REPO_ROOT / "scripts" / "ci_path_guard.py"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from ci_path_guard import classify  # noqa: E402

PAPER = "papers/ab/PMC1234567"
CLEAN = [f"{PAPER}/paper.yaml", f"{PAPER}/claims.yaml", "datasets/GSE1/manifest.yaml", "datasets/GSE1/parse.py"]


def test_clean_content_change_passes() -> None:
    res = classify(CLEAN)
    assert res.kind == "content" and not res.failed
    assert res.papers == [PAPER] and res.datasets == ["datasets/GSE1"]


def test_dataset_only_and_several_datasets_pass() -> None:
    res = classify(["datasets/GSE1/parse.py", "datasets/GSE2/manifest.yaml"])
    assert res.kind == "content" and res.datasets == ["datasets/GSE1", "datasets/GSE2"]


@pytest.mark.parametrize("tooling_path", ["src/a4b/checker.py", "tests/test_x.py", ".github/workflows/ci.yml", "README.md", "scripts/ci_path_guard.py"])
def test_content_plus_tooling_fails(tooling_path: str) -> None:
    res = classify(CLEAN + [tooling_path])
    assert res.failed and any(tooling_path in r for r in res.reasons)


def test_two_paper_folders_fail() -> None:
    res = classify([f"{PAPER}/paper.yaml", "papers/cd/PMC7654321/paper.yaml"])
    assert res.failed and any("more than one paper" in r for r in res.reasons)


def test_pure_tooling_is_routed_not_failed() -> None:
    res = classify(["src/a4b/checker.py", "docs/PROJECT_PLAN.md", "examples/papers/PMC_DEMO/PMC0000001/paper.yaml", "papers/README.md"])
    assert res.kind == "tooling" and not res.failed
    assert res.reasons == ["tooling, needs owner review"]


def test_empty_change_list() -> None:
    res = classify([])
    assert res.kind == "empty" and not res.failed


@pytest.mark.parametrize("bad", ["papers/ab/../../src/x.py", "/etc/passwd", "papers//ab/x/y.yaml", "papers\\ab\\x\\y"])
def test_unusable_paths_fail(bad: str) -> None:
    assert classify([bad]).failed


def test_odd_content_names_fail() -> None:
    assert classify(["papers/ab/PMC 1/paper.yaml"]).failed
    assert classify(["datasets/$(x)/parse.py"]).failed


def _run(stdin: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(GUARD), *args], input=stdin, text=True, capture_output=True)


def test_cli_exit_codes_and_github_output(tmp_path: Path) -> None:
    out = tmp_path / "out"
    ok = _run("\n".join(CLEAN) + "\n", "--github-output", str(out))
    assert ok.returncode == 0
    assert out.read_text().splitlines() == ["kind=content", f"papers={PAPER}", "datasets=datasets/GSE1"]
    assert _run("\n".join(CLEAN + ["src/a4b/cli.py"]) + "\n").returncode == 1
    assert _run("src/a4b/cli.py\n").returncode == 0
    assert _run("").returncode == 0


def test_cli_null_separated_input() -> None:
    assert _run(f"{PAPER}/paper.yaml\0src/a4b/cli.py\0", "--null").returncode == 1
    assert _run(f"{PAPER}/paper.yaml\0", "--null").returncode == 0


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def test_workflow_has_no_pull_request_target_or_secrets(workflow: dict) -> None:
    text = WORKFLOW.read_text()
    assert "pull_request_target" not in text
    assert "secrets." not in text
    triggers = workflow[True]
    assert set(triggers) == {"push", "pull_request"}


def test_workflow_permissions_are_read_only(workflow: dict) -> None:
    assert workflow["permissions"] == {"contents": "read"}
    for name, job in workflow["jobs"].items():
        assert job.get("permissions", workflow["permissions"]) == {"contents": "read"}, name


def test_workflow_uses_only_github_actions_and_no_deploy(workflow: dict) -> None:
    uses = [s["uses"] for job in workflow["jobs"].values() for s in job["steps"] if "uses" in s]
    assert uses and all(u.startswith("actions/") for u in uses), uses
    text = WORKFLOW.read_text()
    assert "pages" not in text.lower() and "deploy" not in text.lower()


def test_stage1_is_static_only(workflow: dict) -> None:
    for name in ("stage1", "stage2"):
        script = "\n".join(s.get("run", "") for s in workflow["jobs"][name]["steps"])
        assert "a4b check-dataset" in script and "--static-only" in script
        assert "parse.py" not in script.replace("never executed", "")
        assert "run-dataset" not in script
    assert workflow["jobs"]["stage2"]["needs"] == ["guard", "stage1"]


def test_copy_folder_replaces_existing_folder_with_pr_version(tmp_path: Path) -> None:
    from ci_copy_folder import copy_folder

    pr, trusted = tmp_path / "pr", tmp_path / "trusted"
    for root, text in ((pr, "new in pull request"), (trusted, "old on main")):
        (root / PAPER).mkdir(parents=True)
        (root / PAPER / "claims.yaml").write_text(text)
    (trusted / PAPER / "deleted_by_pr.yaml").write_text("x")
    copy_folder(pr, trusted, PAPER)
    assert (trusted / PAPER / "claims.yaml").read_text() == "new in pull request"
    assert not (trusted / PAPER / "PMC1234567").exists()
    assert not (trusted / PAPER / "deleted_by_pr.yaml").exists()


def test_copy_folder_adds_new_folder_and_rejects_missing(tmp_path: Path) -> None:
    from ci_copy_folder import copy_folder

    (tmp_path / "pr" / "datasets/G1").mkdir(parents=True)
    (tmp_path / "pr" / "datasets/G1" / "manifest.yaml").write_text("m")
    (tmp_path / "trusted").mkdir()
    copy_folder(tmp_path / "pr", tmp_path / "trusted", "datasets/G1")
    assert (tmp_path / "trusted/datasets/G1/manifest.yaml").read_text() == "m"
    with pytest.raises(FileNotFoundError):
        copy_folder(tmp_path / "pr", tmp_path / "trusted", "datasets/G2")


def test_stage2_uses_copy_script(workflow: dict) -> None:
    script = "\n".join(s.get("run", "") for s in workflow["jobs"]["stage2"]["steps"])
    assert script.count("trusted/scripts/ci_copy_folder.py") == 1
    assert "cp -a" not in script


def _step(workflow: dict, job: str, step_id: str) -> dict:
    return next(s for s in workflow["jobs"][job]["steps"] if s.get("id") == step_id)


def _run_select(workflow: dict, tmp_path: Path, base_has_guard: bool) -> tuple[str, str]:
    (tmp_path / "trusted" / "scripts").mkdir(parents=True)
    if base_has_guard:
        (tmp_path / "trusted" / "scripts" / "ci_path_guard.py").write_text("")
    out = tmp_path / "gh_output"
    res = subprocess.run(
        ["bash", "-e", "-c", _step(workflow, "guard", "select")["run"]],
        cwd=tmp_path, env={"GITHUB_OUTPUT": str(out), "PATH": "/usr/bin:/bin"}, text=True, capture_output=True, check=True,
    )
    return out.read_text().strip(), res.stdout


def test_guard_comes_from_base_branch_when_present(workflow: dict, tmp_path: Path) -> None:
    out, stdout = _run_select(workflow, tmp_path, base_has_guard=True)
    assert out == "guard=trusted/scripts/ci_path_guard.py"
    assert "::warning::" not in stdout


def test_guard_bootstrap_warns_and_uses_pr_copy(workflow: dict, tmp_path: Path) -> None:
    out, stdout = _run_select(workflow, tmp_path, base_has_guard=False)
    assert out == "guard=pr/scripts/ci_path_guard.py"
    assert "::warning::" in stdout


def test_guard_job_checks_out_base_and_runs_selected_guard(workflow: dict) -> None:
    steps = workflow["jobs"]["guard"]["steps"]
    assert any(s.get("with", {}).get("path") == "trusted" and "base.ref" in s["with"]["ref"] for s in steps if "uses" in s)
    run = _step(workflow, "guard", "guard")
    assert run["env"]["GUARD"] == "${{ steps.select.outputs.guard }}"
    assert '"$GUARD"' in run["run"] and "scripts/ci_path_guard.py" not in run["run"]


def _tree(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)


def test_stage2_copies_every_folder_before_any_check(workflow: dict) -> None:
    script = "\n".join(s.get("run", "") for s in workflow["jobs"]["stage2"]["steps"])
    assert script.count("ci_copy_folder.py") == 1
    assert script.index("ci_copy_folder.py") < script.index("a4b check-paper") < script.index("a4b check-dataset")
    assert "$papers $datasets" in script


@pytest.mark.slow
def test_paper_passes_and_static_dataset_check_requires_copied_dataset(tmp_path: Path) -> None:
    import os
    import shutil

    from ci_copy_folder import copy_all

    pr, trusted = tmp_path / "pr", tmp_path / "trusted"
    shutil.copytree(REPO_ROOT / "examples", pr, symlinks=False)
    shutil.copytree(REPO_ROOT / "examples", trusted, symlinks=False)
    shutil.rmtree(trusted / "papers")
    shutil.rmtree(trusted / "datasets")
    shutil.move(str(pr / "papers" / "PMC_DEMO" / "PMC0000001"), str(pr / "papers" / "PMC0000" / "PMC0000001"))
    shutil.rmtree(pr / "papers" / "PMC_DEMO")
    paper, dataset = "papers/PMC0000/PMC0000001", "datasets/GSE_DEMO_01"
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}

    def check_paper() -> int:
        return subprocess.run(
            [
                sys.executable, "-m", "a4b.cli", "check-paper",
                "--text", str(trusted / "trusted_corpus" / "PMC0000001.txt"),
                str(trusted / paper),
            ],
            env=env, capture_output=True,
        ).returncode

    def check_dataset() -> int:
        return subprocess.run(
            [sys.executable, "-m", "a4b.cli", "check-dataset", "--static-only", str(trusted / dataset)],
            env=env, capture_output=True,
        ).returncode

    copy_all(pr, trusted, [paper])
    assert check_paper() == 0
    assert check_dataset() != 0
    copy_all(pr, trusted, [paper, dataset])
    assert check_dataset() == 0


def test_stage1_has_all_folders_in_one_tree(workflow: dict) -> None:
    steps = workflow["jobs"]["stage1"]["steps"]
    assert any(s.get("uses", "").startswith("actions/checkout@") and "with" not in s for s in steps)


def test_symlink_inside_content_folder_is_refused_naming_the_path(tmp_path: Path) -> None:
    from ci_copy_folder import copy_all, verify_folder

    pr, trusted = tmp_path / "pr", tmp_path / "trusted"
    _tree(pr, {f"{PAPER}/claims.yaml": "x"})
    (pr / PAPER / "paper.yaml").symlink_to("/etc/passwd")
    trusted.mkdir()
    with pytest.raises(ValueError, match=f"{PAPER}/paper.yaml"):
        verify_folder(pr, PAPER)
    with pytest.raises(ValueError, match="symlink"):
        copy_all(pr, trusted, [PAPER])
    assert not (trusted / PAPER).exists()


def test_symlinked_folder_and_nested_symlink_are_refused(tmp_path: Path) -> None:
    from ci_copy_folder import verify_folder

    _tree(tmp_path, {"elsewhere/a.txt": "x", "datasets/G1/sub/f.txt": "x"})
    (tmp_path / "datasets/G2").symlink_to(tmp_path / "elsewhere")
    (tmp_path / "datasets/G1/sub/link").symlink_to("f.txt")
    with pytest.raises(ValueError, match="datasets/G2"):
        verify_folder(tmp_path, "datasets/G2")
    with pytest.raises(ValueError, match="datasets/G1/sub/link"):
        verify_folder(tmp_path, "datasets/G1")


def test_stage1_runs_verify_before_checks(workflow: dict) -> None:
    script = "\n".join(s.get("run", "") for s in workflow["jobs"]["stage1"]["steps"])
    assert script.index("ci_copy_folder.py --verify") < script.index("a4b check-paper")


def test_removed_folder_fails_in_verify_and_copy(tmp_path: Path) -> None:
    from ci_copy_folder import copy_all

    (tmp_path / "pr").mkdir()
    _tree(tmp_path / "trusted", {f"{PAPER}/claims.yaml": "old"})
    with pytest.raises(FileNotFoundError, match="owner review"):
        copy_all(tmp_path / "pr", tmp_path / "trusted", [PAPER])
    res = subprocess.run([sys.executable, str(REPO_ROOT / "scripts/ci_copy_folder.py"), "--verify", str(tmp_path / "pr"), PAPER], capture_output=True, text=True)
    assert res.returncode == 1 and "owner review" in res.stdout and PAPER in res.stdout


def test_workflow_states_it_is_advisory() -> None:
    assert WORKFLOW.read_text().startswith("# Advisory only")


def test_ci_tests_step_emits_error_annotations_on_failure() -> None:
    ci = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    step = ci["jobs"]["tests"]["steps"][-1]
    script = step.get("run", "")
    assert "pytest" in script and "-n auto" in script
    assert "::error" in script
    assert "sys.exit(rc)" in script
