#!/usr/bin/env python3
"""Build a local release directly from a git checkout and atomically activate it.

Single-owner contract: this script acquires the same `<deploy-root>/.deploy.lock` as
`server/deploy_site.py`. Disable `a4b-deploy.timer` when enabling `a4b-local-build.timer`
so bundle deploys and local builds never alternate `current`.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

DEFAULT_SITE_URL = "https://agents4bio.com"
DEFAULT_GITHUB_REPO = "Harlan144/Agents4Bio"
DEFAULT_KEEP_RELEASES = 3
DEFAULT_STEP_TIMEOUT = 5400
DEFAULT_FTS_TIMEOUT = 1200
DEFAULT_SMOKE_TIMEOUT = 30
FTS_DB_FILENAME = "a4b_map_fts.sqlite"
DEFAULT_RESTART_CMD = ("systemctl", "--user", "restart", "a4b-server.service")
LOCK_FILENAME = ".deploy.lock"
_CHUNK_BYTES = 1 << 20

_COMMIT_40_RE = re.compile(r"^[0-9a-f]{40}$")
_COMMIT_PREFIX_RE = re.compile(r"^[0-9a-f]{7,40}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_REQUIRED_MAP_TABLES = frozenset({"meta", "papers", "nodes", "links", "claims"})
_OK_STATUS_RESULTS = frozenset({"deployed", "ok", "noop"})


class LocalBuildError(RuntimeError):
    """Raised when local site building, validation, or activation fails."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant {token!r}")


def _loads_strict_json(raw: str, label: str) -> Any:
    try:
        return json.loads(raw, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise LocalBuildError(f"invalid JSON in {label}: {exc}") from exc


def _atomic_write_text(dest: Path, text: str, mode: int = 0o644) -> None:
    if dest.is_symlink():
        raise LocalBuildError(f"refusing to overwrite symlink: {dest}")
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dest)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _write_status(
    deploy_root: Path,
    *,
    last_deploy_result: str,
    detail: str,
    build_commit: str = "",
    deployed_at: str | None = None,
    release_dir: str = "",
) -> None:
    payload: dict[str, Any] = {
        "schema_version": 1,
        "build_commit": build_commit,
        "bundle_sha256": "",
        "deployed_at": deployed_at,
        "last_deploy_result": last_deploy_result,
        "last_deploy_at": _utc_now_iso(),
        "consecutive_mismatches": 0,
        "detail": " ".join(detail.split()),
    }
    if release_dir:
        payload["release_dir"] = release_dir
    _atomic_write_text(deploy_root / "status.json", json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _validate_github_repo(value: str) -> str:
    clean = value.strip()
    if not _GITHUB_REPO_RE.fullmatch(clean) or ".." in clean or any(p in {".", ".."} for p in clean.split("/")):
        raise LocalBuildError(f"invalid --github-repo: {value!r}")
    return clean


def _validate_site_url(value: str) -> str:
    clean = value.strip()
    if not clean or not (clean.startswith("https://") or clean.startswith("http://")):
        raise LocalBuildError(f"invalid --site-url: {value!r}")
    return clean


def _validate_port(port: int, label: str) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise LocalBuildError(f"invalid {label}: {port!r}")
    return port


def _validate_real_dir(path: Path, label: str, *, must_exist: bool = True) -> Path:
    if path.is_symlink():
        raise LocalBuildError(f"refusing symlinked {label}: {path}")
    if path.exists():
        if not path.is_dir():
            raise LocalBuildError(f"{label} must be a directory: {path}")
    elif must_exist:
        raise LocalBuildError(f"{label} does not exist: {path}")
    return path


def _validate_cache_dir(raw: str | Path | None) -> Path | None:
    if raw is None or not str(raw).strip():
        return None
    p = Path(str(raw).strip())
    if p.is_symlink():
        raise LocalBuildError(f"refusing symlinked cache dir: {p}")
    if p.exists() and not p.is_dir():
        raise LocalBuildError(f"cache dir must be a directory: {p}")
    return p


def _validate_registry_index(raw: str | Path | None) -> Path | None:
    if raw is None or not str(raw).strip():
        return None
    p = Path(str(raw).strip())
    if p.is_symlink():
        raise LocalBuildError(f"refusing symlinked registry index: {p}")
    if p.is_dir():
        raise LocalBuildError(f"registry index must be a file, not a directory: {p}")
    return p


def _validate_in_progress_json(raw: str | Path | None) -> Path | None:
    if raw is None or not str(raw).strip():
        return None
    p = Path(str(raw).strip())
    if p.is_symlink() or not p.is_file():
        raise LocalBuildError(f"--in-progress-json must be a regular file (not symlink): {p}")
    return p


def _acquire_lock(lock_path: Path) -> Any | None:
    """Acquire non-blocking exclusive flock; return None if already held."""
    if lock_path.is_symlink():
        raise LocalBuildError(f"refusing symlinked lock file: {lock_path}")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    fh = os.fdopen(fd, "r+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        fh.close()
        if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return None
        raise LocalBuildError(f"failed to lock {lock_path}: {exc}") from exc
    return fh


def _resolve_python_bin(deploy_root: Path, python_bin: str | Path | None) -> Path:
    """Require an explicit build venv interpreter; never fall back to the lean server venv."""
    del deploy_root
    if python_bin is None or not str(python_bin).strip():
        raise LocalBuildError(
            "explicit --python (or A4B_BUILD_PYTHON) build venv interpreter is required; "
            "refusing to default to the lean server venv"
        )
    cand = Path(str(python_bin).strip())
    if not cand.is_file() or not os.access(cand, os.X_OK):
        raise LocalBuildError(f"python executable not found or not executable: {cand}")
    return cand


def _git_head_commit(repo_root: Path, *, timeout: int = 60) -> str:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "GIT_TERMINAL_PROMPT": "0",
    }
    cmd = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-C",
        str(repo_root),
        "rev-parse",
        "HEAD",
    ]
    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise LocalBuildError(f"git rev-parse HEAD timed out after {timeout}s") from exc
    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip() or f"rc={proc.returncode}"
        raise LocalBuildError(f"git rev-parse HEAD failed: {err[:400]}")
    sha = proc.stdout.strip().lower()
    if not _COMMIT_40_RE.fullmatch(sha):
        raise LocalBuildError(f"git rev-parse HEAD returned invalid commit SHA: {sha!r}")
    return sha


def _current_release_dir(deploy_root: Path, releases_dir: Path) -> Path | None:
    current_link = deploy_root / "current"
    if not current_link.is_symlink():
        return None
    try:
        target = current_link.resolve(strict=True)
        rel_res = releases_dir.resolve()
    except OSError:
        return None
    if target == rel_res or not target.is_relative_to(rel_res) or not target.is_dir():
        return None
    return target


def _read_current_build_commit(deploy_root: Path, releases_dir: Path) -> str | None:
    status_path = deploy_root / "status.json"
    if status_path.is_symlink():
        raise LocalBuildError(f"refusing symlinked status.json: {status_path}")
    active_dir = _current_release_dir(deploy_root, releases_dir)
    if active_dir is None:
        return None

    meta_path = active_dir / "release_meta.json"
    if meta_path.is_symlink():
        raise LocalBuildError(f"refusing symlinked release_meta.json: {meta_path}")
    if meta_path.is_file():
        doc = _loads_strict_json(meta_path.read_text(encoding="utf-8"), str(meta_path))
        if isinstance(doc, dict):
            commit = doc.get("build_commit")
            if isinstance(commit, str) and _COMMIT_40_RE.fullmatch(commit.lower()):
                return commit.lower()

    if status_path.is_file():
        status_doc = _loads_strict_json(status_path.read_text(encoding="utf-8"), str(status_path))
        if isinstance(status_doc, dict) and status_doc.get("last_deploy_result") in _OK_STATUS_RESULTS:
            commit = status_doc.get("build_commit")
            if isinstance(commit, str) and _COMMIT_40_RE.fullmatch(commit.lower()):
                return commit.lower()
    return None


def _read_prior_deployed_at(deploy_root: Path) -> str | None:
    status_path = deploy_root / "status.json"
    if status_path.is_symlink() or not status_path.is_file():
        return None
    try:
        doc = _loads_strict_json(status_path.read_text(encoding="utf-8"), str(status_path))
    except (OSError, LocalBuildError):
        return None
    if isinstance(doc, dict) and isinstance(doc.get("deployed_at"), str):
        return doc["deployed_at"]
    return None


def _sigterm_handler(_signum: int, _frame: Any) -> None:
    raise SystemExit(143)


def _format_failure_detail(exc: BaseException) -> str:
    if isinstance(exc, SystemExit):
        return f"interrupted (SystemExit: {exc.code})"
    return str(exc) or type(exc).__name__


def _cleanup_stale_staging_dirs(releases_dir: Path) -> None:
    if not releases_dir.is_dir():
        return
    for entry in releases_dir.glob(".staging-*"):
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)


def _build_env(*, repo_root: Path, head_commit: str, registry_index: Path | None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONPATH": str(repo_root / "src"),
        "GITHUB_SHA": head_commit,
    }
    if os.environ.get("TMPDIR"):
        env["TMPDIR"] = os.environ["TMPDIR"]
    if registry_index is not None:
        env["A4B_REGISTRY_INDEX"] = str(registry_index)
    tax_dir = os.environ.get("A4B_TAXONOMY_DIR", "").strip()
    if tax_dir:
        env["A4B_TAXONOMY_DIR"] = tax_dir
    return env


def _preflight_build_python(
    py_bin: Path,
    *,
    repo_root: Path,
    env: dict[str, str],
    timeout: int,
) -> None:
    required: list[str] = []
    if (repo_root / "src" / "a4b" / "compiler.py").is_file():
        required.extend(["numpy", "pandas", "pyarrow"])
    if (repo_root / "web" / "site_common.py").is_file():
        required.extend(["jinja2", "yaml", "jsonschema"])
    if not required:
        return
    code = (
        "import importlib.util, json, sys\n"
        "mods = json.loads(sys.argv[1])\n"
        "missing = [m for m in mods if importlib.util.find_spec(m) is None]\n"
        "if missing:\n"
        "    print(','.join(missing), file=sys.stderr)\n"
        "    raise SystemExit(1)\n"
    )
    proc = _run_step(
        "preflight imports",
        [str(py_bin), "-P", "-c", code, json.dumps(required)],
        cwd=repo_root,
        env=env,
        timeout=min(timeout, 60),
    )
    del proc


def _run_step(
    label: str,
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise LocalBuildError(f"step {label} timed out after {timeout}s") from exc
    except OSError as exc:
        raise LocalBuildError(f"step {label} failed to launch: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        if len(detail) > 1200:
            detail = f"...{detail[-1200:]}"
        raise LocalBuildError(f"step {label} failed (rc={proc.returncode}): {detail}")
    return proc


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_BYTES):
            h.update(chunk)
    return h.hexdigest()


def _build_release_fts_index(
    stage_dir: Path,
    *,
    fts_python: Path,
    repo_root: Path,
    env: dict[str, str],
    fts_timeout: int = DEFAULT_FTS_TIMEOUT,
) -> Path:
    """Build and validate read-only FTS5 index `map/a4b_map_fts.sqlite` inside `stage_dir`."""
    db_path = stage_dir / "map" / "a4b_map.sqlite"
    fts_path = stage_dir / "map" / FTS_DB_FILENAME
    if fts_path.is_symlink():
        raise LocalBuildError(f"refusing symlinked map/{FTS_DB_FILENAME}: {fts_path}")

    _run_step(
        "build-fts",
        [
            str(fts_python),
            "-P",
            "-c",
            "import sys; from a4b.server.fts import main; raise SystemExit(main(sys.argv[1:]))",
            "--map-db",
            str(db_path),
            "--out",
            str(fts_path),
        ],
        cwd=repo_root,
        env=env,
        timeout=fts_timeout,
    )

    if fts_path.is_symlink() or not fts_path.is_file() or fts_path.stat().st_size <= 0:
        raise LocalBuildError(f"validation failed: map/{FTS_DB_FILENAME} missing, symlinked, or empty")
    os.chmod(fts_path, 0o644)

    fts_uri = f"{fts_path.resolve().as_uri()}?mode=ro&immutable=1"
    try:
        fconn = sqlite3.connect(fts_uri, uri=True)
    except sqlite3.Error as exc:
        raise LocalBuildError(f"validation failed: cannot open map/{FTS_DB_FILENAME}: {exc}") from exc
    try:
        meta_rows = fconn.execute("SELECT schema_version, build_commit FROM fts_meta").fetchall()
        if len(meta_rows) != 1 or str(meta_rows[0][0]) != "1":
            raise LocalBuildError(f"validation failed: malformed fts_meta in map/{FTS_DB_FILENAME}")
        fconn.execute("SELECT count(*) FROM search_docs").fetchone()
        fconn.execute("SELECT rowid FROM search_fts WHERE search_fts MATCH '\"a4b_smoke_probe\"' LIMIT 1").fetchall()
    except sqlite3.Error as exc:
        raise LocalBuildError(f"validation failed: FTS5 index query error: {exc}") from exc
    finally:
        fconn.close()
    return fts_path


def _validate_stage_output(stage_dir: Path, head_commit: str) -> dict[str, Any]:
    index_path = stage_dir / "site" / "index.html"
    if index_path.is_symlink() or not index_path.is_file() or index_path.stat().st_size <= 0:
        raise LocalBuildError("validation failed: site/index.html missing, symlinked, or empty")

    map_dir = stage_dir / "map"
    if map_dir.is_symlink() or not map_dir.is_dir():
        raise LocalBuildError("validation failed: map/ directory missing or symlinked")

    db_path = map_dir / "a4b_map.sqlite"
    sha_path = map_dir / "a4b_map.sqlite.sha256"
    if db_path.is_symlink() or not db_path.is_file() or db_path.stat().st_size <= 0:
        raise LocalBuildError("validation failed: map/a4b_map.sqlite missing, symlinked, or empty")
    if sha_path.is_symlink() or not sha_path.is_file() or sha_path.stat().st_size <= 0:
        raise LocalBuildError("validation failed: map/a4b_map.sqlite.sha256 missing, symlinked, or empty")

    sha_tokens = sha_path.read_text(encoding="utf-8").strip().split()
    if not sha_tokens or not _SHA256_HEX_RE.fullmatch(sha_tokens[0].lower()):
        raise LocalBuildError("validation failed: malformed map/a4b_map.sqlite.sha256")
    if len(sha_tokens) >= 2 and Path(sha_tokens[1].lstrip("*")).name != "a4b_map.sqlite":
        raise LocalBuildError("validation failed: unexpected filename in map/a4b_map.sqlite.sha256")
    actual_sha = _sha256_file(db_path)
    if actual_sha != sha_tokens[0].lower():
        raise LocalBuildError(
            f"validation failed: map/a4b_map.sqlite SHA-256 mismatch ({actual_sha} != {sha_tokens[0].lower()})"
        )

    uri = f"{db_path.resolve().as_uri()}?mode=ro&immutable=1"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise LocalBuildError(f"validation failed: cannot open map/a4b_map.sqlite: {exc}") from exc
    try:
        tables = [
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if r[0]
        ]
        missing = sorted(_REQUIRED_MAP_TABLES - set(tables))
        if missing:
            raise LocalBuildError(f"validation failed: map/a4b_map.sqlite missing required tables: {missing}")

        for tbl in tables:
            escaped_tbl = tbl.replace('"', '""')
            cols = conn.execute(f'PRAGMA table_info("{escaped_tbl}")').fetchall()
            col_names = {str(r[1]).lower() for r in cols}
            if "quote" in col_names:
                raise LocalBuildError(f"validation failed: table {tbl!r} contains forbidden quote column")
            if tbl == "claims" and "evidence_summary" in col_names:
                non_empty = conn.execute(
                    "SELECT 1 FROM claims WHERE evidence_summary IS NOT NULL AND TRIM(evidence_summary) != '' LIMIT 1"
                ).fetchone()
                if non_empty is not None:
                    raise LocalBuildError("validation failed: claims.evidence_summary must be empty/null")

        meta_rows = conn.execute("SELECT build_commit FROM meta").fetchall()
        if len(meta_rows) != 1:
            raise LocalBuildError(f"validation failed: expected 1 row in meta table, got {len(meta_rows)}")
        db_commit = str(meta_rows[0][0] or "").strip().lower()
        if not _COMMIT_PREFIX_RE.fullmatch(db_commit) or not head_commit.startswith(db_commit):
            raise LocalBuildError(
                f"validation failed: SQLite meta.build_commit {db_commit!r} does not match HEAD {head_commit!r}"
            )
    except sqlite3.Error as exc:
        raise LocalBuildError(f"validation failed: SQLite query error: {exc}") from exc
    finally:
        conn.close()

    return {"map_sqlite_sha256": actual_sha, "meta_build_commit": db_commit}


def _resolve_reusable_venv(deploy_root: Path, releases_dir: Path, python_bin: Path) -> Path:
    active_dir = _current_release_dir(deploy_root, releases_dir)
    if active_dir is not None:
        cur_venv = active_dir / "venv"
        if cur_venv.exists():
            real_venv = cur_venv.resolve(strict=True)
            venv_py = real_venv / "bin" / "python"
            if real_venv.is_dir() and venv_py.is_file() and os.access(venv_py, os.X_OK):
                return real_venv
    if python_bin.parent.name == "bin":
        cand_venv = python_bin.parent.parent
        if (cand_venv / "pyvenv.cfg").is_file():
            return cand_venv.resolve(strict=True)
    raise LocalBuildError(
        "cannot locate reusable venv from current/venv or --python; pass --skip-venv-link if running without a venv"
    )


def _link_venv(stage_dir: Path, real_venv: Path) -> Path:
    dest = stage_dir / "venv"
    if dest.exists() or dest.is_symlink():
        raise LocalBuildError(f"refusing to overwrite existing venv path: {dest}")
    os.symlink(str(real_venv), dest)
    return dest / "bin" / "python"


def _smoke_check_server(
    stage_dir: Path,
    head_commit: str,
    *,
    venv_python: Path,
    smoke_port: int,
    timeout: int,
    env: dict[str, str],
) -> None:
    cmd = [
        str(venv_python),
        "-P",
        "-m",
        "a4b.server",
        "--bundle",
        str(stage_dir),
        "--host",
        "127.0.0.1",
        "--port",
        str(smoke_port),
        "--disable-api",
    ]
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as stderr_fh:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=stderr_fh, env=env, text=True)
        deadline = time.monotonic() + max(1.0, float(timeout))
        last_err = "health endpoint did not respond"
        try:
            while True:
                if proc.poll() is not None:
                    stderr_fh.seek(0)
                    stderr_txt = stderr_fh.read(4096).strip()
                    raise LocalBuildError(f"smoke server exited prematurely ({proc.returncode}): {stderr_txt[:400]}")
                conn: http.client.HTTPConnection | None = None
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", smoke_port, timeout=2)
                    conn.request("GET", "/health")
                    resp = conn.getresponse()
                    raw = resp.read(1 << 20)
                    if resp.status == 200:
                        doc = _loads_strict_json(raw.decode("utf-8"), "/health")
                        reported = str(doc.get("build_commit") or "").strip().lower() if isinstance(doc, dict) else ""
                        if (
                            isinstance(doc, dict)
                            and doc.get("status") == "ok"
                            and _COMMIT_PREFIX_RE.fullmatch(reported)
                            and head_commit.startswith(reported)
                        ):
                            return
                        last_err = f"unexpected /health payload: {doc!r}"
                    else:
                        last_err = f"/health returned HTTP {resp.status}"
                except (OSError, http.client.HTTPException, ValueError, LocalBuildError) as exc:
                    last_err = str(exc)
                finally:
                    if conn is not None:
                        conn.close()
                if time.monotonic() >= deadline:
                    raise LocalBuildError(f"smoke check failed on 127.0.0.1:{smoke_port}/health: {last_err}")
                time.sleep(0.15)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


def _switch_current_symlink(deploy_root: Path, current_link: Path, rel_target: str | None) -> None:
    if rel_target is None:
        if current_link.exists() or current_link.is_symlink():
            current_link.unlink()
        return
    tmp_link = deploy_root / f".current.tmp.{os.getpid()}"
    if tmp_link.exists() or tmp_link.is_symlink():
        tmp_link.unlink()
    os.symlink(rel_target, tmp_link)
    os.replace(tmp_link, current_link)


def _run_restart(cmd: list[str]) -> None:
    env = os.environ.copy()
    if cmd and Path(cmd[0]).name == "systemctl" and not env.get("XDG_RUNTIME_DIR"):
        env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60, check=False)
    except subprocess.TimeoutExpired as exc:
        raise LocalBuildError("server restart command timed out after 60s") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise LocalBuildError(f"server restart command failed: {detail[:400]}")


def _prune_old_releases(
    releases_dir: Path,
    *,
    active_target: Path,
    keep: int,
) -> list[str]:
    rel_res = releases_dir.resolve()
    active_res = active_target.resolve()
    candidates = [
        entry
        for entry in releases_dir.iterdir()
        if not entry.name.startswith(".") and entry.is_dir() and not entry.is_symlink()
    ]
    candidates.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
    kept = candidates[:keep]
    protected: set[Path] = {active_res, *(p.resolve() for p in kept)}

    for keep_dir in [active_target, *kept]:
        venv_path = keep_dir / "venv"
        if venv_path.is_symlink() or venv_path.exists():
            try:
                venv_res = venv_path.resolve(strict=True)
            except OSError:
                continue
            if venv_res.is_relative_to(rel_res) and venv_res != rel_res:
                owner = rel_res / venv_res.relative_to(rel_res).parts[0]
                protected.add(owner.resolve())

    removed: list[str] = []
    for cand in candidates[keep:]:
        if cand.resolve() in protected:
            continue
        shutil.rmtree(cand)
        removed.append(cand.name)
    return removed


def _unique_release_dir(releases_dir: Path, base_name: str) -> Path:
    cand = releases_dir / base_name
    if not cand.exists() and not cand.is_symlink():
        return cand
    suffix = 1
    while True:
        alt = releases_dir / f"{base_name}-{os.getpid()}-{suffix}"
        if not alt.exists() and not alt.is_symlink():
            return alt
        suffix += 1


def _build_local_site_locked(
    repo_root: Path,
    deploy_root: Path,
    releases_dir: Path,
    *,
    python_bin: str | Path | None,
    site_url: str,
    github_repo: str,
    cache_dir: Path | None,
    registry_index: Path | None,
    in_progress_json: Path | None,
    keep_releases: int,
    step_timeout: int,
    fts_timeout: int,
    skip_fts: bool,
    smoke_port: int | None,
    smoke_timeout: int,
    restart_cmd: list[str] | None,
    no_restart: bool,
    skip_venv_link: bool,
    force: bool,
) -> tuple[int, dict[str, Any]]:
    current_link = deploy_root / "current"
    if (current_link.exists() or current_link.is_symlink()) and not current_link.is_symlink():
        raise LocalBuildError(f"refusing to replace non-symlink {current_link}")

    head_commit = _git_head_commit(repo_root, timeout=min(step_timeout, 120))
    current_commit = _read_current_build_commit(deploy_root, releases_dir)
    prior_deployed_at = _read_prior_deployed_at(deploy_root)
    if not force and current_commit == head_commit:
        return 0, {
            "status": "noop",
            "build_commit": head_commit,
            "deploy_root": str(deploy_root),
        }

    def _record_build_failure(msg: str) -> None:
        status_path = deploy_root / "status.json"
        if status_path.is_symlink():
            return
        try:
            _write_status(
                deploy_root,
                last_deploy_result="failed",
                detail=msg,
                build_commit=current_commit or "",
                deployed_at=prior_deployed_at,
            )
        except Exception as status_exc:
            print(f"build_local_site warning: failed to write failure status.json: {status_exc}", file=sys.stderr)

    try:
        py_bin = _resolve_python_bin(deploy_root, python_bin)
        papers_root = _validate_real_dir(repo_root / "papers", "papers directory")
        build_py = repo_root / "web" / "build.py"
        if build_py.is_symlink() or not build_py.is_file():
            raise LocalBuildError(f"web/build.py missing or symlinked: {build_py}")

        env = _build_env(repo_root=repo_root, head_commit=head_commit, registry_index=registry_index)
        _preflight_build_python(py_bin, repo_root=repo_root, env=env, timeout=step_timeout)

        reusable_venv = None if skip_venv_link else _resolve_reusable_venv(deploy_root, releases_dir, py_bin)
        if cache_dir is not None:
            if cache_dir.is_symlink():
                raise LocalBuildError(f"refusing symlinked cache dir: {cache_dir}")
            if not cache_dir.exists():
                cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.chmod(cache_dir, 0o700)
            elif not cache_dir.is_dir():
                raise LocalBuildError(f"cache dir must be a directory: {cache_dir}")
    except BaseException as exc:
        _record_build_failure(_format_failure_detail(exc))
        raise

    stage_dir: Path | None = None
    activated = False
    try:
        _cleanup_stale_staging_dirs(releases_dir)

        ts = _utc_stamp()
        short_sha = head_commit[:12]
        stage_dir = Path(tempfile.mkdtemp(prefix=f".staging-{short_sha}-{ts}-", dir=releases_dir))
        os.chmod(stage_dir, 0o755)
        work_dir = stage_dir / "work"
        views_dir = work_dir / "views"
        export_dir = work_dir / "export"
        map_dir = stage_dir / "map"
        site_dir = stage_dir / "site"
        for d in (work_dir, views_dir, export_dir, map_dir, site_dir):
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o755)

        folders_proc = _run_step(
            "diseases",
            [str(py_bin), "-P", "-m", "a4b.cli", "diseases", "--root", str(repo_root)],
            cwd=repo_root,
            env=env,
            timeout=step_timeout,
        )
        curies_proc = _run_step(
            "diseases --curie",
            [str(py_bin), "-P", "-m", "a4b.cli", "diseases", "--root", str(repo_root), "--curie"],
            cwd=repo_root,
            env=env,
            timeout=step_timeout,
        )
        folders = [ln.strip() for ln in folders_proc.stdout.splitlines() if ln.strip()]
        curies = [ln.strip() for ln in curies_proc.stdout.splitlines() if ln.strip()]
        if not folders or not curies:
            raise LocalBuildError("a4b diseases returned an empty disease list")

        src_dirs: list[str] = []
        for folder in folders:
            if "/" in folder or "\\" in folder or folder in {".", ".."}:
                raise LocalBuildError(f"invalid disease folder from a4b diseases: {folder!r}")
            ot_dir = _validate_real_dir(
                repo_root / "imports" / "open_targets_open_core" / folder,
                f"open-core views dir for {folder}",
            )
            src_dirs.append(str(ot_dir))

        _run_step(
            "ot-materialize-views",
            [str(py_bin), "-P", "-m", "a4b.cli", "ot-materialize-views", *src_dirs, "--out-dir", str(views_dir)],
            cwd=repo_root,
            env=env,
            timeout=step_timeout,
        )
        export_cmd = [
            str(py_bin),
            "-P",
            "-m",
            "a4b.cli",
            "export-site-data",
            *curies,
            "--papers-root",
            str(papers_root),
            "--views-dir",
            str(views_dir),
            "--out-dir",
            str(export_dir),
            "--release-dir",
            str(map_dir),
            "--github-repo",
            github_repo,
        ]
        if cache_dir is not None:
            export_cmd.extend(["--cache-dir", str(cache_dir)])
        _run_step("export-site-data", export_cmd, cwd=repo_root, env=env, timeout=step_timeout)

        map_meta_path = map_dir / "map_release_meta.json"
        if map_meta_path.is_symlink() or not map_meta_path.is_file():
            raise LocalBuildError(f"missing or symlinked map_release_meta.json: {map_meta_path}")

        build_cmd = [
            str(py_bin),
            "-I",
            str(build_py),
            "--export-dir",
            str(export_dir),
            "--site-url",
            site_url,
            "--github-repo",
            github_repo,
            "--map-release-meta",
            str(map_meta_path),
            "--out-dir",
            str(site_dir),
        ]
        if in_progress_json is not None:
            build_cmd.extend(["--in-progress-json", str(in_progress_json)])
        _run_step("web/build.py", build_cmd, cwd=repo_root, env=env, timeout=step_timeout)

        if not skip_fts:
            fts_python = (reusable_venv / "bin" / "python") if reusable_venv is not None else py_bin
            _build_release_fts_index(
                stage_dir,
                fts_python=fts_python,
                repo_root=repo_root,
                env=env,
                fts_timeout=fts_timeout,
            )

        val_info = _validate_stage_output(stage_dir, head_commit)

        smoke_python = py_bin
        if reusable_venv is not None:
            smoke_python = _link_venv(stage_dir, reusable_venv)

        if smoke_port is not None:
            smoke_env = {k: v for k, v in env.items() if k != "PYTHONPATH"}
            _smoke_check_server(
                stage_dir,
                head_commit,
                venv_python=smoke_python,
                smoke_port=smoke_port,
                timeout=smoke_timeout,
                env=smoke_env,
            )

        shutil.rmtree(work_dir)

        deployed_at = _utc_now_iso()
        final_dir = _unique_release_dir(releases_dir, f"{short_sha}-local-{ts}")
        release_meta = {
            "schema_version": 1,
            "build_commit": head_commit,
            "built_at": deployed_at,
            "source": "local",
            "map_sqlite_sha256": val_info["map_sqlite_sha256"],
            "meta_build_commit": val_info["meta_build_commit"],
            "release_dir": final_dir.name,
        }
        _atomic_write_text(
            stage_dir / "release_meta.json",
            json.dumps(release_meta, indent=2, sort_keys=True) + "\n",
            mode=0o644,
        )

        prev_link_target = os.readlink(current_link) if current_link.is_symlink() else None
        prev_resolved = current_link.resolve() if current_link.is_symlink() and current_link.exists() else None
        effective_restart_cmd = restart_cmd if restart_cmd is not None else list(DEFAULT_RESTART_CMD)

        activated = True
        restarted = False
        os.replace(stage_dir, final_dir)
        stage_dir = None
        try:
            _switch_current_symlink(deploy_root, current_link, f"releases/{final_dir.name}")
            if not no_restart:
                _run_restart(effective_restart_cmd)
                restarted = True
            _write_status(
                deploy_root,
                last_deploy_result="deployed",
                detail=f"deployed {final_dir.name}",
                build_commit=head_commit,
                deployed_at=deployed_at,
                release_dir=final_dir.name,
            )
        except BaseException as act_exc:
            in_main = threading.current_thread() is threading.main_thread()
            prev_rb_sigterm: Any = None
            if in_main:
                prev_rb_sigterm = signal.getsignal(signal.SIGTERM)
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            try:
                rollback_notes: list[str] = []
                link_restored = False
                try:
                    _switch_current_symlink(deploy_root, current_link, prev_link_target)
                    link_restored = True
                except Exception as rb_exc:
                    rollback_notes.append(f"symlink restore failed: {rb_exc}")

                safe_to_delete = link_restored and not restarted
                if link_restored and restarted and not no_restart:
                    if prev_link_target is not None:
                        try:
                            _run_restart(effective_restart_cmd)
                            safe_to_delete = True
                        except Exception as rb_restart_exc:
                            rollback_notes.append(
                                f"rollback restart failed (keeping {final_dir.name} for running server): {rb_restart_exc}"
                            )
                    else:
                        rollback_notes.append(
                            f"no prior release to restart onto (keeping {final_dir.name} for running server)"
                        )

                if safe_to_delete and (prev_resolved is None or final_dir.resolve() != prev_resolved):
                    shutil.rmtree(final_dir, ignore_errors=True)
                note = f"; {'; '.join(rollback_notes)}" if rollback_notes else ""
                try:
                    _write_status(
                        deploy_root,
                        last_deploy_result="failed",
                        detail=f"rolled back {final_dir.name}: {_format_failure_detail(act_exc)}{note}",
                        build_commit=current_commit or "",
                        deployed_at=prior_deployed_at,
                    )
                except Exception as status_exc:
                    status_note = f"rollback status.json write failed: {status_exc}"
                    rollback_notes.append(status_note)
                    print(f"build_local_site warning: {status_note}", file=sys.stderr)
                    note = f"; {'; '.join(rollback_notes)}"
                if isinstance(act_exc, (KeyboardInterrupt, SystemExit)):
                    raise act_exc
                raise LocalBuildError(f"activation failed for {final_dir.name}: {act_exc}{note}") from act_exc
            finally:
                if in_main and prev_rb_sigterm is not None:
                    signal.signal(signal.SIGTERM, prev_rb_sigterm)

        removed = _prune_old_releases(releases_dir, active_target=final_dir, keep=keep_releases)
        return 0, {
            "status": "deployed",
            "build_commit": head_commit,
            "release_dir": str(final_dir),
            "map_sqlite_sha256": val_info["map_sqlite_sha256"],
            "pruned": removed,
        }
    except BaseException as exc:
        if not activated:
            _record_build_failure(_format_failure_detail(exc))
        raise
    finally:
        if stage_dir is not None and stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)


def build_local_site(
    repo_root: str | Path,
    deploy_root: str | Path,
    *,
    python_bin: str | Path | None = None,
    site_url: str = DEFAULT_SITE_URL,
    github_repo: str = DEFAULT_GITHUB_REPO,
    cache_dir: str | Path | None = None,
    registry_index: str | Path | None = None,
    in_progress_json: str | Path | None = None,
    keep_releases: int = DEFAULT_KEEP_RELEASES,
    step_timeout: int = DEFAULT_STEP_TIMEOUT,
    fts_timeout: int = DEFAULT_FTS_TIMEOUT,
    skip_fts: bool = False,
    smoke_port: int | None = None,
    smoke_timeout: int = DEFAULT_SMOKE_TIMEOUT,
    restart_cmd: list[str] | None = None,
    no_restart: bool = False,
    skip_venv_link: bool = False,
    force: bool = False,
    lock_file: str | Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Build a release from `repo_root` into `deploy_root` and flip `current` atomically."""
    if isinstance(keep_releases, bool) or keep_releases < 1:
        raise LocalBuildError(f"invalid --keep-releases: {keep_releases!r}")
    if isinstance(step_timeout, bool) or step_timeout < 1:
        raise LocalBuildError(f"invalid --step-timeout: {step_timeout!r}")
    if isinstance(fts_timeout, bool) or fts_timeout < 1:
        raise LocalBuildError(f"invalid --fts-timeout: {fts_timeout!r}")
    if isinstance(smoke_timeout, bool) or smoke_timeout < 1:
        raise LocalBuildError(f"invalid --smoke-timeout: {smoke_timeout!r}")
    if smoke_port is not None:
        _validate_port(smoke_port, "--smoke-port")
    clean_site_url = _validate_site_url(site_url)
    clean_github_repo = _validate_github_repo(github_repo)
    rpath = _validate_real_dir(Path(repo_root), "repo root")
    dpath = _validate_real_dir(Path(deploy_root), "deploy root", must_exist=False)
    cdir = _validate_cache_dir(cache_dir)
    reg_idx = _validate_registry_index(registry_index)
    in_prog = _validate_in_progress_json(in_progress_json)

    dpath.mkdir(parents=True, exist_ok=True)
    releases_dir = _validate_real_dir(dpath / "releases", "releases directory", must_exist=False)
    releases_dir.mkdir(exist_ok=True)
    os.chmod(releases_dir, 0o755)

    lpath = Path(lock_file) if lock_file is not None else (dpath / LOCK_FILENAME)
    lock_fh = _acquire_lock(lpath)
    if lock_fh is None:
        return 0, {"status": "locked", "lock_file": str(lpath)}
    prev_sigterm: Any = None
    installed_sigterm = False
    if threading.current_thread() is threading.main_thread():
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _sigterm_handler)
        installed_sigterm = True
    try:
        return _build_local_site_locked(
            rpath,
            dpath,
            releases_dir,
            python_bin=python_bin,
            site_url=clean_site_url,
            github_repo=clean_github_repo,
            cache_dir=cdir,
            registry_index=reg_idx,
            in_progress_json=in_prog,
            keep_releases=keep_releases,
            step_timeout=step_timeout,
            fts_timeout=fts_timeout,
            skip_fts=skip_fts,
            smoke_port=smoke_port,
            smoke_timeout=smoke_timeout,
            restart_cmd=restart_cmd,
            no_restart=no_restart,
            skip_venv_link=skip_venv_link,
            force=force,
        )
    finally:
        if installed_sigterm and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
        lock_fh.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build static site and map SQLite from a local repo checkout and atomically activate it."
    )
    parser.add_argument(
        "--repo-root",
        default=os.environ.get("A4B_BUILD_REPO_ROOT") or os.environ.get("A4B_SUBMIT_REPO_ROOT"),
        help="Path to local git checkout (env A4B_BUILD_REPO_ROOT or A4B_SUBMIT_REPO_ROOT)",
    )
    parser.add_argument(
        "--deploy-root",
        default=os.environ.get("A4B_DEPLOY_ROOT"),
        help="Deployment root directory holding releases/, current, and status.json (env A4B_DEPLOY_ROOT)",
    )
    parser.add_argument(
        "--python",
        default=os.environ.get("A4B_BUILD_PYTHON", ""),
        help="Explicit build venv Python executable with datasets/jinja2 deps (env A4B_BUILD_PYTHON)",
    )
    parser.add_argument(
        "--site-url",
        default=os.environ.get("A4B_SITE_URL", DEFAULT_SITE_URL),
        help=f"Site base URL passed to web/build.py (default: {DEFAULT_SITE_URL})",
    )
    parser.add_argument(
        "--github-repo",
        default=os.environ.get("A4B_GITHUB_REPO", DEFAULT_GITHUB_REPO),
        help=f"GitHub OWNER/REPO (default: {DEFAULT_GITHUB_REPO})",
    )
    parser.add_argument(
        "--cache-dir",
        default=os.environ.get("A4B_BUILD_CACHE_DIR", ""),
        help="Optional content-addressed build cache directory for export-site-data (env A4B_BUILD_CACHE_DIR)",
    )
    parser.add_argument(
        "--registry-index",
        default=os.environ.get("A4B_REGISTRY_INDEX", ""),
        help="Optional path to registry_v1.sqlite (env A4B_REGISTRY_INDEX)",
    )
    parser.add_argument(
        "--in-progress-json",
        default=os.environ.get("A4B_IN_PROGRESS_JSON", ""),
        help="Optional JSON file for in-progress PR counts passed to web/build.py",
    )
    parser.add_argument(
        "--keep-releases",
        type=int,
        default=DEFAULT_KEEP_RELEASES,
        help=f"Number of release directories to keep (default: {DEFAULT_KEEP_RELEASES})",
    )
    parser.add_argument(
        "--step-timeout",
        type=int,
        default=DEFAULT_STEP_TIMEOUT,
        help=f"Per-step subprocess timeout in seconds (default: {DEFAULT_STEP_TIMEOUT})",
    )
    parser.add_argument(
        "--fts-timeout",
        type=int,
        default=DEFAULT_FTS_TIMEOUT,
        help=f"FTS5 index build timeout in seconds (default: {DEFAULT_FTS_TIMEOUT})",
    )
    parser.add_argument(
        "--skip-fts",
        action="store_true",
        help=f"Skip prebuilding map/{FTS_DB_FILENAME}",
    )
    parser.add_argument(
        "--smoke-port",
        type=int,
        default=None,
        help="Optional loopback port for live a4b.server /health smoke check before activation",
    )
    parser.add_argument(
        "--smoke-timeout",
        type=int,
        default=DEFAULT_SMOKE_TIMEOUT,
        help=f"Smoke check timeout in seconds (default: {DEFAULT_SMOKE_TIMEOUT})",
    )
    parser.add_argument(
        "--restart-cmd",
        default=None,
        help="Optional shell-quoted restart command replacing systemctl --user restart a4b-server.service",
    )
    parser.add_argument("--no-restart", action="store_true", help="Skip restarting a4b-server.service")
    parser.add_argument("--skip-venv-link", action="store_true", help="Skip linking venv into staged release")
    parser.add_argument("--force", action="store_true", help="Rebuild even if HEAD matches current build_commit")
    parser.add_argument(
        "--lock-file",
        default=None,
        help=f"Override lock file path (default: <deploy-root>/{LOCK_FILENAME}, shared with deploy_site.py)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if not args.repo_root or not str(args.repo_root).strip():
        print(json.dumps({"status": "failed", "error": "--repo-root is required"}))
        return 1
    if not args.deploy_root or not str(args.deploy_root).strip():
        print(json.dumps({"status": "failed", "error": "--deploy-root is required"}))
        return 1

    try:
        restart_cmd = shlex.split(args.restart_cmd) if args.restart_cmd else None
        rc, result = build_local_site(
            args.repo_root,
            args.deploy_root,
            python_bin=args.python or None,
            site_url=args.site_url,
            github_repo=args.github_repo,
            cache_dir=args.cache_dir or None,
            registry_index=args.registry_index or None,
            in_progress_json=args.in_progress_json or None,
            keep_releases=args.keep_releases,
            step_timeout=args.step_timeout,
            fts_timeout=args.fts_timeout,
            skip_fts=args.skip_fts,
            smoke_port=args.smoke_port,
            smoke_timeout=args.smoke_timeout,
            restart_cmd=restart_cmd,
            no_restart=args.no_restart,
            skip_venv_link=args.skip_venv_link,
            force=args.force,
            lock_file=args.lock_file,
        )
    except (LocalBuildError, OSError, ValueError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, indent=2, sort_keys=True))
        return 1

    print(json.dumps(result, indent=2, sort_keys=True))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
