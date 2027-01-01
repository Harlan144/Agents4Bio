"""Tests for server/sync_code.py and clock-deploy systemd units."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "server"))

import sync_code as SC  # noqa: E402


def _git_env() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test-user-local",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test-user-local",
    }


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=_git_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_remote_and_work(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    remote.mkdir()
    _git(remote, "init", "--bare", "-b", "clock-deploy")
    work.mkdir()
    _git(work, "init", "-b", "clock-deploy")
    _git(work, "remote", "add", "origin", str(remote))

    (work / "server" / "systemd").mkdir(parents=True)
    (work / "server" / "sync_code.py").write_text("#!/usr/bin/env python3\nV = 1\n", encoding="utf-8")
    (work / "server" / "incremental_update.py").write_text("#!/usr/bin/env python3\nV = 1\n", encoding="utf-8")
    (work / "server" / "systemd" / "a4b-code-sync.service").write_text("[Unit]\nDescription=v1\n", encoding="utf-8")
    (work / "server" / "systemd" / "a4b-server.service").write_text("[Unit]\nDescription=srv1\n", encoding="utf-8")
    (work / "server" / "systemd" / "a4b-deploy.service").write_text("[Unit]\nDescription=ignored\n", encoding="utf-8")
    (work / "server" / "systemd" / "a4b-submit-flush.service").write_text("[Unit]\nDescription=ignored\n", encoding="utf-8")
    (work / "README.md").write_text("hello\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "initial")
    _git(work, "push", "-u", "origin", "clock-deploy")
    return remote, work


def _commit_and_push(work: Path, msg: str) -> str:
    _git(work, "add", "-A")
    _git(work, "commit", "-m", msg)
    _git(work, "push", "origin", "clock-deploy")
    return _git(work, "rev-parse", "HEAD")


def _common_kwargs(tmp_path: Path, remote: Path) -> dict[str, object]:
    return {
        "code_repo": tmp_path / "code",
        "remote_url": str(remote),
        "branch": "clock-deploy",
        "server_dir": tmp_path / "srv",
        "build_venv": tmp_path / "venv",
        "deploy_root": tmp_path / "site",
        "systemd_user_dir": tmp_path / "systemd-user",
        "no_pip": True,
        "no_restart": True,
    }


def test_initial_clone_sync_and_noop(tmp_path: Path) -> None:
    remote, work = _init_remote_and_work(tmp_path)
    sha1 = _git(work, "rev-parse", "HEAD")
    kw = _common_kwargs(tmp_path, remote)

    res1 = SC.sync_code(**kw)
    assert res1["status"] == "applied"
    assert res1["commit"] == sha1
    assert res1["previous_commit"] is None
    assert res1["branch"] == "clock-deploy"
    assert res1["restart_needed"] is True
    assert res1["restarted_server"] is False
    assert sorted(res1["scripts_updated"]) == ["incremental_update.py", "sync_code.py"]
    assert sorted(res1["units_updated"]) == ["a4b-code-sync.service", "a4b-server.service"]

    script_dst = tmp_path / "srv" / "server" / "sync_code.py"
    assert script_dst.is_file()
    assert stat.S_IMODE(script_dst.stat().st_mode) == 0o755

    unit_dir = tmp_path / "systemd-user"
    assert (unit_dir / "a4b-code-sync.service").is_file()
    assert stat.S_IMODE((unit_dir / "a4b-code-sync.service").stat().st_mode) == 0o644
    assert (unit_dir / "a4b-server.service").is_file()
    assert not (unit_dir / "a4b-deploy.service").exists()
    assert not (unit_dir / "a4b-submit-flush.service").exists()

    state = json.loads((tmp_path / "site" / "code_sync_state.json").read_text(encoding="utf-8"))
    assert state["applied_commit"] == sha1
    assert state["branch"] == "clock-deploy"
    assert state["restarted_server"] is False
    assert isinstance(state["applied_at"], str) and state["applied_at"].endswith("Z")

    res2 = SC.sync_code(**kw)
    assert res2 == {"status": "noop", "commit": sha1, "branch": "clock-deploy"}


def test_advancing_remote_computes_restart_needed(tmp_path: Path) -> None:
    remote, work = _init_remote_and_work(tmp_path)
    kw = _common_kwargs(tmp_path, remote)
    SC.sync_code(**kw)

    # Docs-only change: no scripts/units updated, no restart.
    (work / "README.md").write_text("docs update\n", encoding="utf-8")
    sha_docs = _commit_and_push(work, "docs only")
    res_docs = SC.sync_code(**kw)
    assert res_docs["status"] == "applied"
    assert res_docs["commit"] == sha_docs
    assert res_docs["scripts_updated"] == []
    assert res_docs["units_updated"] == []
    assert res_docs["restart_needed"] is False

    # Server script change: script updated, no restart.
    (work / "server" / "incremental_update.py").write_text("#!/usr/bin/env python3\nV = 2\n", encoding="utf-8")
    sha_script = _commit_and_push(work, "script only")
    res_script = SC.sync_code(**kw)
    assert res_script["commit"] == sha_script
    assert res_script["scripts_updated"] == ["incremental_update.py"]
    assert res_script["units_updated"] == []
    assert res_script["restart_needed"] is False
    assert "V = 2" in (tmp_path / "srv" / "server" / "incremental_update.py").read_text(encoding="utf-8")

    # Server Python module change: restart required.
    srv_mod = work / "src" / "a4b" / "server" / "app.py"
    srv_mod.parent.mkdir(parents=True, exist_ok=True)
    srv_mod.write_text("X = 1\n", encoding="utf-8")
    _commit_and_push(work, "touch server module")
    res_srv = SC.sync_code(**kw)
    assert res_srv["restart_needed"] is True

    # Web asset change: restart required.
    web_file = work / "web" / "assets" / "app.js"
    web_file.parent.mkdir(parents=True, exist_ok=True)
    web_file.write_text("// updated\n", encoding="utf-8")
    _commit_and_push(work, "touch web asset")
    res_web = SC.sync_code(**kw)
    assert res_web["restart_needed"] is True

    # a4b-server.service unit change: unit updated and restart required.
    (work / "server" / "systemd" / "a4b-server.service").write_text("[Unit]\nDescription=srv2\n", encoding="utf-8")
    _commit_and_push(work, "touch server unit")
    res_unit = SC.sync_code(**kw)
    assert res_unit["units_updated"] == ["a4b-server.service"]
    assert res_unit["restart_needed"] is True


def test_lock_held_returns_locked(tmp_path: Path) -> None:
    remote, _ = _init_remote_and_work(tmp_path)
    kw = _common_kwargs(tmp_path, remote)
    lock_path = tmp_path / "site" / "code_sync.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        res = SC.sync_code(**kw)
    assert res["status"] == "locked"
    assert res["lock_file"] == str(lock_path)


@pytest.mark.parametrize("bad_branch", ["", "-bad", "main..other", "a//b", "bad branch", "bad;cmd"])
def test_invalid_branch_fails_loudly(tmp_path: Path, bad_branch: str) -> None:
    with pytest.raises(SC.CodeSyncError, match="invalid branch name"):
        SC.sync_code(
            code_repo=tmp_path / "code",
            remote_url=str(tmp_path / "unused"),
            branch=bad_branch,
            server_dir=tmp_path / "srv",
            build_venv=tmp_path / "venv",
            deploy_root=tmp_path / "site",
            systemd_user_dir=tmp_path / "systemd-user",
            no_pip=True,
            no_restart=True,
        )


def test_systemd_unit_contracts() -> None:
    svc = (REPO_ROOT / "server" / "systemd" / "a4b-code-sync.service").read_text(encoding="utf-8")
    tmr = (REPO_ROOT / "server" / "systemd" / "a4b-code-sync.timer").read_text(encoding="utf-8")

    for directive in (
        "Type=oneshot",
        "UMask=0077",
        "NoNewPrivileges=yes",
        "PrivateTmp=yes",
        "ProtectHome=read-only",
        "MemoryMax=2G",
        "TimeoutStartSec=300",
        "Environment=A4B_CODE_BRANCH=clock-deploy",
        "EnvironmentFile=-%h/.config/a4b/code-sync.env",
        "ExecStart=/bin/sh ",
    ):
        assert directive in svc, f"service missing {directive!r}"

    assert "ReadWritePaths=%h/a4b-code %h/a4b-server %h/a4b-build-venv %h/a4b-site %h/.config/systemd/user" in svc
    for directive in ("OnBootSec=45s", "OnUnitActiveSec=2min", "RandomizedDelaySec=10s", "Persistent=true"):
        assert directive in tmr, f"timer missing {directive!r}"
    assert "WantedBy=timers.target" in tmr

    assert "a4b-code-sync.service" in SC.MANAGED_SYSTEMD_UNITS
    assert "a4b-code-sync.timer" in SC.MANAGED_SYSTEMD_UNITS
    assert "a4b-deploy.service" not in SC.MANAGED_SYSTEMD_UNITS
    assert "a4b-local-build.service" not in SC.MANAGED_SYSTEMD_UNITS
    assert "a4b-submit-flush.service" not in SC.MANAGED_SYSTEMD_UNITS
    assert len(SC.MANAGED_SYSTEMD_UNITS) == 11
