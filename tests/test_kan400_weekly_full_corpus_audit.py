"""Tests for the weekly scheduled full-corpus CI audit workflow (KAN-400)."""

from pathlib import Path
import re

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "weekly_full_corpus_audit.yml"
CI_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
USES_RE = re.compile(r"^\s*-?\s*uses:\s*(\S+)\s*(?:#\s*(\S+))?\s*$")

REQUIRED_FULL_CORPUS_ENV = {
    "A4B_FULL_CORPUS_TESTS": "1",
    "A4B_KAN291_ALL_PAPERS": "1",
    "A4B_TEST_FULL_CORPUS": "1",
}

EXPECTED_TEST_FILES = {
    "tests/test_kan103_verification_status.py",
    "tests/test_format_versions.py",
    "tests/test_kan194_claim_id_collision.py",
    "tests/test_kan195_bounds_and_zero_claims.py",
    "tests/test_kan268_nonreuse_free_text.py",
    "tests/test_kan351_site_build_scaling.py",
    "tests/test_kan146_claim_equivalence.py",
    "tests/test_kan197_pr1_export_speedups.py",
    "tests/test_kan197_scale_export_and_map.py",
    "tests/test_kan291_incremental_gate_dryrun.py",
    "tests/test_kan264_feeds.py",
    "tests/test_kan355_real_corpus_bundle.py",
    "tests/test_lab_server_p1.py",
}


def _load_workflow() -> dict:
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _triggers(wf: dict) -> dict:
    # YAML 1.1 parses bare `on:` as boolean True.
    return wf["on"] if "on" in wf else wf[True]


def _ci_action_pins() -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in CI_PATH.read_text(encoding="utf-8").splitlines():
        m = USES_RE.match(line)
        if not m:
            continue
        action, sha = m.group(1).split("@", 1)
        assert re.fullmatch(r"[0-9a-f]{40}", sha), f"ci.yml action not SHA-pinned: {m.group(1)}"
        pins.setdefault(action, sha)
    assert pins
    return pins


def test_triggers_are_schedule_and_dispatch_only() -> None:
    wf = _load_workflow()
    trig = _triggers(wf)
    assert set(trig.keys()) == {"schedule", "workflow_dispatch"}
    schedule = trig["schedule"]
    assert isinstance(schedule, list) and len(schedule) == 1
    cron = schedule[0]["cron"]
    fields = cron.split()
    assert len(fields) == 5, cron
    # Weekly on Sunday (day-of-week == 0).
    assert fields[2] == "*" and fields[3] == "*" and fields[4] == "0", cron

    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert not re.search(r"\b(pull_request|pull_request_target|issue_comment|workflow_run)\b", raw)


def test_permissions_concurrency_and_no_secrets() -> None:
    wf = _load_workflow()
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert wf["permissions"] == {"contents": "read"}
    assert "secrets." not in raw

    concurrency = wf["concurrency"]
    assert "weekly-full-corpus-audit" in concurrency["group"]
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'workflow_dispatch' }}"

    assert list(wf["jobs"].keys()) == ["audit"]
    job = wf["jobs"]["audit"]
    assert "permissions" not in job
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 90
    assert job["strategy"]["fail-fast"] is False


def test_actions_are_sha_pinned_matching_ci() -> None:
    ci_pins = _ci_action_pins()
    found = []
    for line in WORKFLOW_PATH.read_text(encoding="utf-8").splitlines():
        m = USES_RE.match(line)
        if not m:
            continue
        action, sha = m.group(1).split("@", 1)
        assert re.fullmatch(r"[\w.-]+/[\w./-]+", action), action
        assert re.fullmatch(r"[0-9a-f]{40}", sha), m.group(1)
        assert re.fullmatch(r"v\d+(\.\d+)*", m.group(2) or ""), m.group(1)
        assert action in ci_pins, f"action not pinned in ci.yml: {action}"
        assert sha == ci_pins[action], f"{action} pinned to {sha}, expected {ci_pins[action]}"
        found.append(action)
    assert {"actions/checkout", "actions/setup-python", "actions/cache"} <= set(found)

    checkout = next(
        s for s in _load_workflow()["jobs"]["audit"]["steps"]
        if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["persist-credentials"] is False


def test_full_corpus_env_disk_step_and_lockfile() -> None:
    wf = _load_workflow()
    job = wf["jobs"]["audit"]
    for key, val in REQUIRED_FULL_CORPUS_ENV.items():
        assert job["env"].get(key) == val, (key, job["env"])

    steps = job["steps"]
    disk_step = next((s for s in steps if s.get("name") == "Free runner disk space"), None)
    assert disk_step is not None
    assert "df -h" in disk_step["run"]
    assert "rm -rf /usr/share/dotnet" in disk_step["run"]

    install_step = next(
        (s for s in steps if "verify_ci_lockfile.py" in str(s.get("run", ""))),
        None,
    )
    assert install_step is not None
    run_text = install_step["run"]
    assert "--lockfile requirements/ci-dev-lock.txt" in run_text
    assert "--extras dev" in run_text
    assert "--include-build-system" in run_text
    assert "pip install --only-binary=:all: --require-hashes -r requirements/ci-dev-lock.txt" in run_text
    assert "pip install --no-deps --no-build-isolation -e ." in run_text

    lock_text = (REPO_ROOT / "requirements" / "ci-dev-lock.txt").read_text(encoding="utf-8")
    assert re.search(r"^pytest==", lock_text, re.MULTILINE)


def test_matrix_shards_cover_existing_test_files_without_duplicates() -> None:
    wf = _load_workflow()
    includes = wf["jobs"]["audit"]["strategy"]["matrix"]["include"]
    assert isinstance(includes, list) and len(includes) >= 3

    seen_shards: set[str] = set()
    seen_files: set[str] = set()
    for entry in includes:
        shard = entry["shard"]
        assert shard not in seen_shards, f"duplicate shard: {shard}"
        seen_shards.add(shard)

        files = entry["tests"].split()
        assert files, f"empty shard: {shard}"
        for rel in files:
            assert rel not in seen_files, f"duplicate test file across shards: {rel}"
            seen_files.add(rel)
            target = REPO_ROOT / rel
            assert target.is_file(), f"referenced test file missing: {rel}"

    assert EXPECTED_TEST_FILES <= seen_files
