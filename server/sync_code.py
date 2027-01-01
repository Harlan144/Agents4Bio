#!/usr/bin/env python3
"""Synchronize the deployed code checkout, wheel, server scripts, and systemd user units."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.error
import urllib.request

def _default_path(*parts: str) -> Path:
    return Path.home().joinpath(*parts)


DEFAULT_REMOTE_URL = "https://github.com/Harlan144/Agents4Bio.git"
DEFAULT_BRANCH = "clock-deploy"
DEFAULT_HEALTH_URL = "http://127.0.0.1:8090/health"
DEFAULT_HEALTH_TIMEOUT_SEC = 15.0

_SAFE_GIT_NAME_RE = re.compile(r"^[A-Za-z0-9._/-]+$")

MANAGED_SYSTEMD_UNITS = (
    "a4b-code-sync.service",
    "a4b-code-sync.timer",
    "a4b-incremental-update.service",
    "a4b-incremental-update.timer",
    "a4b-server.service",
    "a4b-repo-sync.service",
    "a4b-repo-sync.timer",
    "a4b-snapshot-export.service",
    "a4b-snapshot-export.timer",
    "a4b-snapshot-publish.service",
    "a4b-snapshot-publish.timer",
)

_RESTART_EXACT_PATHS = frozenset(
    {
        "src/a4b/feeds.py",
        "src/a4b/dataset_aliases.py",
        "src/a4b/claim_identity.py",
        "server/systemd/a4b-server.service",
    }
)
_RESTART_PREFIXES = ("src/a4b/server/", "web/")


class CodeSyncError(RuntimeError):
    """Raised when code sync, install, unit sync, or server restart fails."""


class CodeSyncLockHeldError(CodeSyncError):
    """Raised when another sync_code process already holds the lock file."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_branch_name(branch: str) -> str:
    clean = branch.strip()
    if (
        not clean
        or clean.startswith("-")
        or ".." in clean
        or "//" in clean
        or not _SAFE_GIT_NAME_RE.fullmatch(clean)
    ):
        raise CodeSyncError(f"invalid branch name: {branch!r}")
    return clean


def _normalize_remote_url(remote_url: str) -> str:
    clean = remote_url.strip()
    if not clean or clean.startswith("-"):
        raise CodeSyncError(f"invalid remote URL: {remote_url!r}")
    if clean.startswith(("http://", "https://", "ssh://", "git@", "file://")):
        return clean
    cand = Path(clean).expanduser()
    if cand.exists():
        return cand.resolve().as_uri()
    return clean


def _git_env() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "GIT_TERMINAL_PROMPT": "0",
    }


def _run_cmd(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: int = 180,
    label: str = "command",
) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CodeSyncError(f"{label} timed out after {timeout}s") from exc
    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip()
        raise CodeSyncError(f"{label} failed (rc={proc.returncode}): {err[:500]}")
    return proc


def _git(
    code_repo: Path,
    *args: str,
    check: bool = True,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    cmd = [
        "git",
        "-C",
        str(code_repo),
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        *args,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=_git_env(),
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CodeSyncError(f"git {' '.join(args)} timed out after {timeout}s") from exc
    if check and proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip()
        raise CodeSyncError(f"git {' '.join(args)} failed (rc={proc.returncode}): {err[:500]}")
    return proc


def _acquire_lock(lock_path: Path) -> Any:
    if lock_path.is_symlink():
        raise CodeSyncError(f"refusing symlinked lock file: {lock_path}")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    fh = os.fdopen(fd, "r+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        fh.close()
        if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            raise CodeSyncLockHeldError(f"lock already held: {lock_path}") from exc
        raise CodeSyncError(f"failed to lock {lock_path}: {exc}") from exc
    return fh


def _load_state(state_path: Path) -> dict[str, Any]:
    if state_path.is_symlink():
        raise CodeSyncError(f"refusing symlinked state file: {state_path}")
    if not state_path.exists():
        return {}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CodeSyncError(f"invalid state file {state_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise CodeSyncError(f"malformed state file {state_path}: expected JSON object")
    return raw


def _atomic_write_bytes(dest: Path, data: bytes, mode: int) -> None:
    if dest.is_symlink():
        raise CodeSyncError(f"refusing symlinked destination: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _sync_file_if_changed(src: Path, dest: Path, mode: int) -> bool:
    if src.is_symlink():
        raise CodeSyncError(f"refusing symlinked source file: {src}")
    if dest.is_symlink():
        raise CodeSyncError(f"refusing symlinked destination file: {dest}")
    src_bytes = src.read_bytes()
    if dest.is_file():
        if dest.read_bytes() == src_bytes:
            return False
    elif dest.exists():
        raise CodeSyncError(f"destination exists and is not a regular file: {dest}")
    _atomic_write_bytes(dest, src_bytes, mode)
    return True


def _clone_or_fetch(code_repo: Path, remote_url: str, branch: str) -> str:
    if code_repo.is_symlink():
        raise CodeSyncError(f"refusing symlinked code repo: {code_repo}")
    git_marker = code_repo / ".git"
    if not git_marker.exists():
        if code_repo.exists() and any(code_repo.iterdir()):
            raise CodeSyncError(f"code repo exists without .git and is non-empty: {code_repo}")
        code_repo.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "clone",
            "--branch",
            branch,
            "--single-branch",
            "--depth",
            "5",
            "--",
            remote_url,
            str(code_repo),
        ]
        _run_cmd(cmd, env=_git_env(), timeout=180, label="git clone")
    else:
        _git(code_repo, "fetch", "--depth", "5", "origin", branch)
        _git(code_repo, "reset", "--hard", "FETCH_HEAD")
    head_sha = _git(code_repo, "rev-parse", "--verify", "HEAD").stdout.strip()
    if not head_sha:
        raise CodeSyncError("git rev-parse HEAD returned empty output")
    return head_sha


def _changed_paths(code_repo: Path, old_sha: str | None, new_sha: str) -> list[str] | None:
    if not old_sha or not isinstance(old_sha, str) or old_sha == new_sha:
        return None
    exists_proc = _git(code_repo, "cat-file", "-e", f"{old_sha}^{{commit}}", check=False)
    if exists_proc.returncode != 0:
        return None
    diff_proc = _git(code_repo, "diff", "--name-only", f"{old_sha}..{new_sha}")
    return sorted({line.strip() for line in diff_proc.stdout.splitlines() if line.strip()})


def needs_server_restart(changed_paths: list[str] | None) -> bool:
    if changed_paths is None:
        return True
    for rel in changed_paths:
        if rel in _RESTART_EXACT_PATHS or rel.startswith(_RESTART_PREFIXES):
            return True
    return False


def _upgrade_wheel(code_repo: Path, build_venv: Path, deploy_root: Path) -> None:
    build_pip = build_venv / "bin" / "pip"
    build_py = build_venv / "bin" / "python"
    if not build_pip.is_file():
        raise CodeSyncError(f"build venv pip not found: {build_pip}")
    if not build_py.is_file():
        raise CodeSyncError(f"build venv python not found: {build_py}")

    _run_cmd(
        [str(build_pip), "install", "--no-deps", str(code_repo)],
        timeout=300,
        label="pip install build venv",
    )

    cur_py = deploy_root / "current" / "venv" / "bin" / "python"
    if cur_py.is_file():
        # Compare venv root directories rather than python binaries, since both often symlink to the system interpreter.
        cur_venv_root = cur_py.parent.parent.resolve()
        build_venv_root = build_venv.resolve()
        if cur_venv_root != build_venv_root:
            purelib_proc = _run_cmd(
                [str(cur_py), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                timeout=30,
                label="resolve current venv purelib",
            )
            purelib = purelib_proc.stdout.strip()
            if not purelib or not Path(purelib).is_dir():
                raise CodeSyncError(f"resolved current venv purelib is not a directory: {purelib!r}")
            _run_cmd(
                [str(build_pip), "install", "--no-deps", "--upgrade", "--target", purelib, str(code_repo)],
                timeout=300,
                label="pip install current venv target",
            )

    _run_cmd(
        [str(build_py), "-c", "import a4b, fastapi, uvicorn"],
        timeout=60,
        label="verify build venv imports",
    )


def _sync_server_scripts(code_repo: Path, server_dir: Path) -> list[str]:
    src_dir = code_repo / "server"
    if not src_dir.is_dir():
        raise CodeSyncError(f"server source directory not found: {src_dir}")
    if server_dir.is_symlink():
        raise CodeSyncError(f"refusing symlinked server dir: {server_dir}")
    dst_dir = server_dir / "server"
    if dst_dir.is_symlink():
        raise CodeSyncError(f"refusing symlinked server scripts dir: {dst_dir}")
    dst_dir.mkdir(parents=True, exist_ok=True)

    updated: list[str] = []
    for src in sorted(src_dir.iterdir()):
        if src.suffix != ".py":
            continue
        if src.is_symlink():
            raise CodeSyncError(f"refusing symlinked server script: {src}")
        if not src.is_file():
            continue
        if _sync_file_if_changed(src, dst_dir / src.name, 0o755):
            updated.append(src.name)
    return updated


def _sync_systemd_units(code_repo: Path, systemd_user_dir: Path) -> list[str]:
    src_dir = code_repo / "server" / "systemd"
    if not src_dir.is_dir():
        raise CodeSyncError(f"systemd unit source directory not found: {src_dir}")
    if systemd_user_dir.is_symlink():
        raise CodeSyncError(f"refusing symlinked systemd user dir: {systemd_user_dir}")
    systemd_user_dir.mkdir(parents=True, exist_ok=True)

    updated: list[str] = []
    for name in MANAGED_SYSTEMD_UNITS:
        src = src_dir / name
        if src.is_symlink():
            raise CodeSyncError(f"refusing symlinked systemd unit: {src}")
        if not src.is_file():
            continue
        if _sync_file_if_changed(src, systemd_user_dir / name, 0o644):
            updated.append(name)
    return updated


def _systemd_env() -> dict[str, str]:
    env = dict(os.environ)
    uid = os.getuid()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    return env


def _poll_health(health_url: str, timeout_sec: float = DEFAULT_HEALTH_TIMEOUT_SEC) -> None:
    deadline = time.monotonic() + timeout_sec
    last_error = "no attempt completed"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=2.0) as resp:
                if resp.status == 200:
                    return
                last_error = f"HTTP {resp.status}"
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_error = str(exc)
        time.sleep(0.5)
    raise CodeSyncError(f"health check failed at {health_url} after {timeout_sec:.0f}s: {last_error}")


def sync_code(
    *,
    code_repo: str | Path | None = None,
    remote_url: str = DEFAULT_REMOTE_URL,
    branch: str = DEFAULT_BRANCH,
    server_dir: str | Path | None = None,
    build_venv: str | Path | None = None,
    deploy_root: str | Path | None = None,
    systemd_user_dir: str | Path | None = None,
    health_url: str = DEFAULT_HEALTH_URL,
    lock_file: str | Path | None = None,
    state_file: str | Path | None = None,
    force: bool = False,
    no_restart: bool = False,
    no_pip: bool = False,
    health_timeout: float = DEFAULT_HEALTH_TIMEOUT_SEC,
) -> dict[str, Any]:
    clean_branch = validate_branch_name(branch)
    norm_remote = _normalize_remote_url(remote_url)

    code_path = Path(code_repo).expanduser() if code_repo is not None else _default_path("a4b-code")
    server_path = Path(server_dir).expanduser() if server_dir is not None else _default_path("a4b-server")
    venv_path = Path(build_venv).expanduser() if build_venv is not None else _default_path("a4b-build-venv")
    deploy_path = Path(deploy_root).expanduser() if deploy_root is not None else _default_path("a4b-site")
    systemd_path = (
        Path(systemd_user_dir).expanduser()
        if systemd_user_dir is not None
        else _default_path(".config", "systemd", "user")
    )
    lock_path = Path(lock_file).expanduser() if lock_file is not None else (deploy_path / "code_sync.lock")
    state_path = (
        Path(state_file).expanduser() if state_file is not None else (deploy_path / "code_sync_state.json")
    )

    try:
        lock_fh = _acquire_lock(lock_path)
    except CodeSyncLockHeldError:
        return {"status": "locked", "lock_file": str(lock_path)}

    try:
        state = _load_state(state_path)
        old_sha = state.get("applied_commit") if isinstance(state.get("applied_commit"), str) else None
        new_sha = _clone_or_fetch(code_path, norm_remote, clean_branch)

        if old_sha == new_sha and not force:
            return {"status": "noop", "commit": new_sha, "branch": clean_branch}

        changed = _changed_paths(code_path, old_sha, new_sha)
        if not no_pip:
            _upgrade_wheel(code_path, venv_path, deploy_path)

        scripts_updated = _sync_server_scripts(code_path, server_path)
        units_updated = _sync_systemd_units(code_path, systemd_path)
        restart_needed = needs_server_restart(changed)
        restarted_server = False

        if not no_restart:
            sd_env = _systemd_env()
            if units_updated:
                _run_cmd(["systemctl", "--user", "daemon-reload"], env=sd_env, timeout=60, label="daemon-reload")
            if restart_needed:
                _run_cmd(
                    ["systemctl", "--user", "restart", "a4b-server.service"],
                    env=sd_env,
                    timeout=60,
                    label="restart a4b-server.service",
                )
                _poll_health(health_url, timeout_sec=health_timeout)
                restarted_server = True

        applied_at = _utc_now_iso()
        state_payload = {
            "applied_commit": new_sha,
            "applied_at": applied_at,
            "branch": clean_branch,
            "scripts_updated": scripts_updated,
            "units_updated": units_updated,
            "restarted_server": restarted_server,
        }
        _atomic_write_bytes(
            state_path,
            (json.dumps(state_payload, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            0o644,
        )
        return {
            "status": "applied",
            "commit": new_sha,
            "previous_commit": old_sha,
            "branch": clean_branch,
            "applied_at": applied_at,
            "scripts_updated": scripts_updated,
            "units_updated": units_updated,
            "restart_needed": restart_needed,
            "restarted_server": restarted_server,
        }
    finally:
        lock_fh.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync code checkout from trusted deploy branch and update server scripts/units."
    )
    parser.add_argument("--code-repo", default=str(_default_path("a4b-code")))
    parser.add_argument("--remote-url", default=DEFAULT_REMOTE_URL)
    parser.add_argument("--branch", default=DEFAULT_BRANCH)
    parser.add_argument("--server-dir", default=str(_default_path("a4b-server")))
    parser.add_argument("--build-venv", default=str(_default_path("a4b-build-venv")))
    parser.add_argument("--deploy-root", default=str(_default_path("a4b-site")))
    parser.add_argument("--systemd-user-dir", default=str(_default_path(".config", "systemd", "user")))
    parser.add_argument("--health-url", default=DEFAULT_HEALTH_URL)
    parser.add_argument("--lock-file", default=None)
    parser.add_argument("--state-file", default=None)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--no-restart", action="store_true")
    parser.add_argument("--no-pip", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        summary = sync_code(
            code_repo=args.code_repo,
            remote_url=args.remote_url,
            branch=args.branch,
            server_dir=args.server_dir,
            build_venv=args.build_venv,
            deploy_root=args.deploy_root,
            systemd_user_dir=args.systemd_user_dir,
            health_url=args.health_url,
            lock_file=args.lock_file,
            state_file=args.state_file,
            force=args.force,
            no_restart=args.no_restart,
            no_pip=args.no_pip,
        )
    except (CodeSyncError, OSError, ValueError) as exc:
        print(f"sync_code failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
