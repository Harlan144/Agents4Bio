"""KAN-325: scoped dual GitHub App token wiring and bot-identity audit tests."""

from __future__ import annotations

from pathlib import Path
import re
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
SCRIPTS_DIR = REPO_ROOT / "scripts"
MIGRATION_DOC = REPO_ROOT / "docs" / "MIGRATION.md"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _paper_gate import common as gate_common  # noqa: E402
from _paper_gate import report as gate_report  # noqa: E402
import check_site_health as health  # noqa: E402
import ci_paper_gate as gate  # noqa: E402
import merge_worker as mw  # noqa: E402
import publish_trusted_verifications as ptv  # noqa: E402
import sweep_paper_gate as sweep  # noqa: E402

CREATE_APP_TOKEN_PIN_RE = re.compile(r"^actions/create-github-app-token@[0-9a-f]{40}$")
SHA_PIN_RE = re.compile(r"^actions/[A-Za-z0-9/_-]+@[0-9a-f]{40}$")
SHA_A = "a" * 40


def _load_wf(name: str) -> tuple[str, dict[str, Any]]:
    raw = (WORKFLOWS_DIR / name).read_text(encoding="utf-8")
    return raw, yaml.safe_load(raw)


def _app_token_steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        s
        for s in job.get("steps") or []
        if str(s.get("uses", "")).startswith("actions/create-github-app-token@")
    ]


def test_bot_identity_constants_and_reexports() -> None:
    assert gate_common.GITHUB_ACTIONS_BOT_ID == 41898282
    assert gate_common.GITHUB_ACTIONS_BOT_LOGIN == "github-actions[bot]"
    assert gate_common.APP_BOT_ID == 368426817
    assert gate_common.APP_BOT_LOGIN == "a4b-gate-merger[bot]"
    assert gate_common.READ_APP_BOT_ID == 368426290
    assert gate_common.READ_APP_BOT_LOGIN == "a4b-gate-reader[bot]"

    for sym in (
        "GITHUB_ACTIONS_BOT_ID",
        "GITHUB_ACTIONS_BOT_LOGIN",
        "APP_BOT_ID",
        "APP_BOT_LOGIN",
        "READ_APP_BOT_ID",
        "READ_APP_BOT_LOGIN",
    ):
        assert getattr(gate, sym) == getattr(gate_common, sym)

    assert mw.APP_BOT_ID == 368426817
    assert mw.APP_BOT_LOGIN == "a4b-gate-merger[bot]"
    assert sweep.APP_BOT_ID == 368426817
    assert sweep.APP_BOT_LOGIN == "a4b-gate-merger[bot]"
    assert sweep.GITHUB_ACTIONS_BOT_ID == 41898282
    assert sweep.GITHUB_ACTIONS_BOT_LOGIN == "github-actions[bot]"

    assert ptv.BOT_LOGIN == "github-actions[bot]"
    assert ptv.BOT_EMAIL == "41898282+github-actions[bot]@users.noreply.github.com"
    assert health.GITHUB_ACTIONS_BOT_ID == 41898282
    assert health.GITHUB_ACTIONS_BOT_LOGIN == "github-actions[bot]"


def test_paper_gate_workflow_uses_read_app_only_in_pushbound_and_gate() -> None:
    raw, wf = _load_wf("paper_gate.yml")
    assert "A4B_APP_ID" not in raw
    assert "A4B_APP_PRIVATE_KEY" not in raw
    assert set(re.findall(r"secrets\.\w+", raw)) == {"secrets.A4B_READ_APP_PRIVATE_KEY"}

    jobs = wf["jobs"]
    assert set(jobs) == {"preflight", "pushbound", "gate", "report", "queue"}

    for jname in ("preflight", "report", "queue"):
        job = jobs[jname]
        assert _app_token_steps(job) == []
        dumped = yaml.safe_dump(job)
        assert "secrets." not in dumped
        assert "vars." not in dumped
        for step in job["steps"]:
            env = step.get("env") or {}
            if "GITHUB_TOKEN" in env:
                assert env["GITHUB_TOKEN"] == "${{ github.token }}"

    expected_token_expr = "${{ steps.app_token.outputs.token || github.token }}"
    expected_read_perms = {
        "pushbound": {
            "permission-contents": "read",
            "permission-pull-requests": "read",
            "permission-actions": "read",
        },
        "gate": {
            "permission-contents": "read",
            "permission-pull-requests": "read",
            "permission-metadata": "read",
        },
    }
    for jname, expected_perms in expected_read_perms.items():
        job = jobs[jname]
        assert all(v == "read" for v in job["permissions"].values())
        tok_steps = _app_token_steps(job)
        assert len(tok_steps) == 1
        step = tok_steps[0]
        assert step.get("id") == "app_token"
        assert step.get("if") == "vars.A4B_READ_APP_ID != ''"
        assert CREATE_APP_TOKEN_PIN_RE.fullmatch(step["uses"])
        w = step.get("with") or {}
        assert w.get("app-id") == "${{ vars.A4B_READ_APP_ID }}"
        assert w.get("private-key") == "${{ secrets.A4B_READ_APP_PRIVATE_KEY }}"
        assert "owner" not in w and "repositories" not in w
        actual_perm_inputs = {k: v for k, v in w.items() if k.startswith("permission-")}
        assert actual_perm_inputs == expected_perms
        assert all(v == "read" for v in actual_perm_inputs.values())

        for s in job["steps"]:
            env = s.get("env") or {}
            if "GITHUB_TOKEN" in env:
                assert env["GITHUB_TOKEN"] == expected_token_expr
            if "pip install" in str(s.get("run") or "") or str(s.get("uses", "")).startswith("actions/cache"):
                assert "app_token" not in yaml.safe_dump(s)
                assert "A4B_READ_APP" not in yaml.safe_dump(s)


def test_merge_worker_workflow_uses_write_app_strictly_scoped_to_repo() -> None:
    raw, wf = _load_wf("merge_worker.yml")
    assert "A4B_READ_APP" not in raw
    assert set(re.findall(r"secrets\.\w+", raw)) == {"secrets.A4B_APP_PRIVATE_KEY"}
    assert set(re.findall(r"vars\.\w+", raw)) == {"vars.A4B_APP_ID"}

    job = wf["jobs"]["merge-worker"]
    assert job["permissions"] == {"contents": "write", "pull-requests": "write", "actions": "write"}

    tok_steps = _app_token_steps(job)
    assert len(tok_steps) == 1
    step = tok_steps[0]
    assert step.get("id") == "app_token"
    assert CREATE_APP_TOKEN_PIN_RE.fullmatch(step["uses"])
    assert SHA_PIN_RE.fullmatch(step["uses"])
    w = step.get("with") or {}
    assert w == {
        "app-id": "${{ vars.A4B_APP_ID }}",
        "private-key": "${{ secrets.A4B_APP_PRIVATE_KEY }}",
        "permission-contents": "write",
        "permission-pull-requests": "write",
        "permission-actions": "write",
    }

    for s in job["steps"]:
        env = s.get("env") or {}
        if "GITHUB_TOKEN" in env:
            assert env["GITHUB_TOKEN"] == "${{ steps.app_token.outputs.token }}"


def test_remaining_workflows_stay_strictly_on_github_token() -> None:
    for wf_name in (
        "trusted_verifications.yml",
        "pages.yml",
        "ci.yml",
        "paper_gate_sweep.yml",
        "health_check.yml",
    ):
        raw, _ = _load_wf(wf_name)
        assert "create-github-app-token" not in raw, wf_name
        assert "A4B_APP" not in raw, wf_name
        assert "A4B_READ_APP" not in raw, wf_name


@pytest.mark.parametrize(
    ("user", "expected"),
    [
        ({"id": 41898282, "login": "github-actions[bot]", "type": "Bot"}, True),
        ({"id": 368426817, "login": "a4b-gate-merger[bot]", "type": "Bot"}, True),
        ({"id": 368426290, "login": "a4b-gate-reader[bot]", "type": "Bot"}, False),
        ({"id": 368426817, "login": "github-actions[bot]", "type": "Bot"}, False),
        ({"id": 41898282, "login": "a4b-gate-merger[bot]", "type": "Bot"}, False),
        ({"id": 368426817, "login": "a4b-gate-merger[bot]", "type": "User"}, False),
        ({"id": True, "login": "a4b-gate-merger[bot]", "type": "Bot"}, False),
        ({"id": 99999999, "login": "evil[bot]", "type": "Bot"}, False),
    ],
)
def test_sticky_comment_bot_identity_enforces_exact_id_login_pairs(
    user: dict[str, Any],
    expected: bool,
) -> None:
    comment = {"id": 101, "user": user, "body": f"{gate.STICKY_MARKER}\nok"}
    assert gate_report._is_gate_bot(comment) is expected
    assert sweep._is_trusted_bot(user) is expected


def test_merge_worker_and_sweep_recognize_merger_app_sticky_comments() -> None:
    bh = gate.compute_body_hash("Paper: PMC1234567\n")
    sticky_body = gate.render_sticky_comment(
        "fail",
        "PMC1234567",
        SHA_A,
        {"mode": "new", "stale_checker": True, "stale_main_sha": "b" * 40, "body_hash": bh, "pr_number": 12},
    )
    merger_comment = {
        "id": 55,
        "user": {"id": gate.APP_BOT_ID, "login": gate.APP_BOT_LOGIN, "type": "Bot"},
        "body": sticky_body,
        "created_at": "2026-12-12T10:00:00Z",
        "updated_at": "2026-12-12T10:00:00Z",
    }
    reader_spoof = {
        "id": 56,
        "user": {"id": gate.READ_APP_BOT_ID, "login": gate.READ_APP_BOT_LOGIN, "type": "Bot"},
        "body": sticky_body,
        "created_at": "2026-12-12T11:00:00Z",
        "updated_at": "2026-12-12T11:00:00Z",
    }
    found = gate_report._find_sticky_comment([reader_spoof, merger_comment])
    assert found == merger_comment
    assert sweep.find_sticky_comment([reader_spoof, merger_comment]) == merger_comment

    blocked, why = mw._sticky_blocks_retry([merger_comment], SHA_A, None, live_base_sha="b" * 40)
    assert blocked is True
    assert "stale_checker" in why


def test_migration_doc_documents_dual_app_tokens_and_bot_ruleset() -> None:
    text = MIGRATION_DOC.read_text(encoding="utf-8")
    for token in (
        "A4B_READ_APP_ID",
        "A4B_READ_APP_PRIVATE_KEY",
        "a4b-gate-reader[bot]",
        "A4B_APP_ID",
        "A4B_APP_PRIVATE_KEY",
        "a4b-gate-merger[bot]",
        "368426817",
        "bot/batch-merge-*",
        "GITHUB_TOKEN",
    ):
        assert token in text, f"docs/MIGRATION.md missing {token!r}"
