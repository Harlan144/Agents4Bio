#!/usr/bin/env python3
"""Incremental local release orchestrator wiring map, reviews, and tiled layout stores.

Single-owner contract: this script acquires the same `<deploy-root>/.deploy.lock` as
`server/deploy_site.py` and `server/build_local_site.py`. Disable `a4b-deploy.timer`
and `a4b-local-build.timer` before enabling `a4b-incremental-update.timer` so only
one updater flips `<deploy-root>/current`.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Iterator

LOCK_FILENAME = ".deploy.lock"
DEFAULT_STATE_DIRNAME = "incremental_state"
STATE_FILENAME = "incremental_state.json"
MAP_DB_FILENAME = "incremental_map.sqlite"
REVIEWS_DB_FILENAME = "incremental_reviews.sqlite"
LAYOUT_DB_FILENAME = "map_layout.sqlite"
TILES_DIRNAME = "tiles"
SERVE_MAP_DB_FILENAME = "a4b_map.sqlite"
SERVE_MAP_SHA256_FILENAME = "a4b_map.sqlite.sha256"
SERVE_FTS_DB_FILENAME = "a4b_map_fts.sqlite"
SERVE_SLOTS_DIRNAME = "serve_slots"
SERVE_SLOT_A = "slot_a"
SERVE_SLOT_B = "slot_b"
VALID_SERVE_SLOTS = (SERVE_SLOT_A, SERVE_SLOT_B)

DEFAULT_KEEP_RELEASES = 3
DEFAULT_STEP_TIMEOUT = 120
DEFAULT_SMOKE_TIMEOUT = 30
DEFAULT_RESTART_CMD = ("systemctl", "--user", "restart", "a4b-server.service")
DEFAULT_SITE_URL = "https://agents4bio.com"
DEFAULT_GITHUB_REPO = "Harlan144/Agents4Bio"

STATE_SCHEMA_VERSION = 1
RELEASE_SCHEMA_VERSION = 1
MAP_SCHEMA_VERSION = "1.0"
REVIEWS_SCHEMA_VERSION = "2"

_CHUNK_BYTES = 1 << 20
_IN_CHUNK_SIZE = 400
_MAX_YAML_BYTES = 5 * 1024 * 1024
_MAX_REVIEW_BYTES = 256 * 1024
_MAX_VERIF_BYTES = 1 * 1024 * 1024

_COMMIT_40_RE = re.compile(r"^[0-9a-f]{40}$")
_COMMIT_PREFIX_RE = re.compile(r"^[0-9a-f]{7,40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SLUG_BAD_RE = re.compile(r"[^a-z0-9._-]+")
_ALLOWED_TOP_DIRS = frozenset({"papers", "reviews", "trusted_verifications"})
_PAPER_DATA_FILENAMES = frozenset({"paper.yaml", "claims.yaml", "experiments.yaml", "data.yaml", "links.yaml"})
_REQUIRED_MAP_TABLES = frozenset(
    {
        "meta",
        "papers",
        "claims",
        "entity_claim_index",
        "node_paper_counts",
        "nodes",
        "bundle_keys",
        "cross_paper_edges",
    }
)
_REQUIRED_SERVE_TABLES = frozenset(
    {
        "meta",
        "papers",
        "nodes",
        "links",
        "claims",
        "claim_diseases",
        "method_performance_claims",
        "open_targets_derived",
        "two_paper_edges",
    }
)
_REQUIRED_REVIEWS_TABLES = frozenset(
    {
        "schema_meta",
        "paper_reviews",
        "review_filings",
        "reviewer_tally",
        "paper_verifications",
        "entered_papers",
        "reviewer_stats",
        "paper_disagreement_summary",
        "quest_members",
        "quest_progress",
    }
)
_REQUIRED_LAYOUT_TABLES = frozenset(
    {
        "meta",
        "nodes",
        "edges",
        "tile_nodes",
        "active_tiles",
        "pending_tiles",
    }
)
_FORBIDDEN_CLAIM_COLS = frozenset({"quote", "evidence_summary"})
_FORBIDDEN_CLAIM_FIELDS = frozenset({"quote", "evidence_summary", "locator", "notes", "note"})


class IncrementalUpdateError(RuntimeError):
    """Raised when incremental release validation, delta application, or activation fails."""


@dataclass(frozen=True)
class DeltaClassification:
    """Classified git delta between two commits."""

    data_only: bool
    non_data_paths: tuple[str, ...]
    changed_paper_dirs: tuple[tuple[str, str], ...]
    deleted_paper_ids: tuple[str, ...]
    changed_review_paths: tuple[str, ...]
    deleted_review_paths: tuple[str, ...]
    changed_verif_paper_ids: tuple[str, ...]
    deleted_verif_paper_ids: tuple[str, ...]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant {token!r}")


def _loads_strict_json(raw: str, label: str) -> Any:
    try:
        return json.loads(raw, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise IncrementalUpdateError(f"invalid JSON in {label}: {exc}") from exc


def _atomic_write_text(dest: Path, text: str, mode: int = 0o644) -> None:
    if dest.is_symlink():
        raise IncrementalUpdateError(f"refusing to overwrite symlink: {dest}")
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


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_BYTES):
            h.update(chunk)
    return h.hexdigest()


def _refuse_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise IncrementalUpdateError(f"refusing symlinked {label}: {path}")


def _refuse_db_symlinks(db_path: Path, label: str) -> None:
    _refuse_symlink(db_path, label)
    if db_path.exists() and not db_path.is_file():
        raise IncrementalUpdateError(f"{label} must be a regular file: {db_path}")
    for suffix in ("-wal", "-shm", "-journal"):
        _refuse_symlink(Path(f"{db_path}{suffix}"), f"{label} sidecar ({suffix})")


def _validate_real_dir(path: Path, label: str, *, must_exist: bool = True) -> Path:
    _refuse_symlink(path, label)
    if path.exists():
        if not path.is_dir():
            raise IncrementalUpdateError(f"{label} must be a directory: {path}")
    elif must_exist:
        raise IncrementalUpdateError(f"{label} does not exist: {path}")
    return path


def _read_regular_bytes(path: Path, label: str, *, max_bytes: int) -> bytes:
    _refuse_symlink(path, label)
    if not path.is_file():
        raise IncrementalUpdateError(f"{label} missing or not a regular file: {path}")
    size = path.stat().st_size
    if size > max_bytes:
        raise IncrementalUpdateError(f"{label} exceeds {max_bytes} byte limit: {path}")
    return path.read_bytes()


def _acquire_lock(lock_path: Path) -> Any | None:
    """Acquire non-blocking exclusive flock; return None if already held."""
    _refuse_symlink(lock_path, "lock file")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    fh = os.fdopen(fd, "r+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        fh.close()
        if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return None
        raise IncrementalUpdateError(f"failed to lock {lock_path}: {exc}") from exc
    return fh


def _sigterm_handler(_signum: int, _frame: Any) -> None:
    raise SystemExit(143)


def _format_failure_detail(
    exc: BaseException,
    *,
    phase: str = "",
    phase_elapsed_s: float | None = None,
    total_elapsed_s: float | None = None,
) -> str:
    if not phase:
        if isinstance(exc, SystemExit):
            return f"interrupted (SystemExit: {exc.code})"
        return str(exc) or type(exc).__name__

    if phase_elapsed_s is not None and total_elapsed_s is not None:
        timing = f"{phase_elapsed_s:.0f}s phase, {total_elapsed_s:.0f}s total"
    elif phase_elapsed_s is not None:
        timing = f"{phase_elapsed_s:.0f}s"
    elif total_elapsed_s is not None:
        timing = f"{total_elapsed_s:.0f}s total"
    else:
        timing = ""

    if isinstance(exc, SystemExit):
        if timing:
            return f"interrupted in {phase} ({timing}; SystemExit: {exc.code})"
        return f"interrupted in {phase} (SystemExit: {exc.code})"
    msg = str(exc) or type(exc).__name__
    if timing:
        return f"{phase} ({timing}): {msg}"
    return f"{phase}: {msg}"


def _write_status(
    deploy_root: Path,
    *,
    last_deploy_result: str,
    detail: str,
    build_commit: str = "",
    deployed_at: str | None = None,
    release_dir: str = "",
    generation: int | None = None,
    mode: str = "incremental",
) -> None:
    payload: dict[str, Any] = {
        "schema_version": 1,
        "mode": mode,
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
    if generation is not None:
        payload["generation"] = generation
    _atomic_write_text(deploy_root / "status.json", json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _read_prior_status(deploy_root: Path) -> tuple[str, str | None]:
    status_path = deploy_root / "status.json"
    _refuse_symlink(status_path, "status.json")
    if not status_path.is_file():
        return "", None
    doc = _loads_strict_json(status_path.read_text(encoding="utf-8"), str(status_path))
    if not isinstance(doc, dict):
        return "", None
    commit = doc.get("build_commit") if isinstance(doc.get("build_commit"), str) else ""
    deployed_at = doc.get("deployed_at") if isinstance(doc.get("deployed_at"), str) else None
    return commit, deployed_at


def _git_env() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "GIT_TERMINAL_PROMPT": "0",
    }


def _run_git(repo_root: Path, args: list[str], *, timeout: int, binary: bool = False) -> subprocess.CompletedProcess[Any]:
    cmd = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-C",
        str(repo_root),
        *args,
    ]
    try:
        return subprocess.run(
            cmd,
            env=_git_env(),
            capture_output=True,
            text=not binary,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise IncrementalUpdateError(f"git {' '.join(args)} timed out after {timeout}s") from exc


def _git_head_commit(repo_root: Path, *, timeout: int) -> str:
    proc = _run_git(repo_root, ["rev-parse", "HEAD"], timeout=timeout)
    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip() or f"rc={proc.returncode}"
        raise IncrementalUpdateError(f"git rev-parse HEAD failed: {err[:400]}")
    sha = proc.stdout.strip().lower()
    if not _COMMIT_40_RE.fullmatch(sha):
        raise IncrementalUpdateError(f"git rev-parse HEAD returned invalid SHA: {sha!r}")
    return sha


def _git_resolve_commit(repo_root: Path, rev: str, *, timeout: int) -> str:
    clean = rev.strip().lower()
    if not _COMMIT_PREFIX_RE.fullmatch(clean):
        raise IncrementalUpdateError(f"invalid commit reference: {rev!r}")
    proc = _run_git(repo_root, ["rev-parse", "--verify", f"{clean}^{{commit}}"], timeout=timeout)
    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip() or f"rc={proc.returncode}"
        raise IncrementalUpdateError(f"git rev-parse --verify {clean} failed: {err[:400]}")
    sha = proc.stdout.strip().lower()
    if not _COMMIT_40_RE.fullmatch(sha):
        raise IncrementalUpdateError(f"git rev-parse returned invalid SHA: {sha!r}")
    return sha


def _script_repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _validate_registry_index(raw: str | Path | None) -> Path | None:
    if raw is None or not str(raw).strip():
        return None
    p = Path(str(raw).strip())
    if p.is_symlink():
        raise IncrementalUpdateError(f"refusing symlinked registry index: {p}")
    if p.is_dir():
        raise IncrementalUpdateError(f"registry index must be a file, not a directory: {p}")
    return p


def _validate_port(port: int, label: str) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise IncrementalUpdateError(f"invalid {label}: {port!r}")
    return port


def _pick_ephemeral_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _subprocess_env(
    *,
    code_repo_root: Path,
    registry_index: Path | None,
    include_pythonpath: bool = True,
) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
    }
    if include_pythonpath:
        env["PYTHONPATH"] = str(code_repo_root / "src")
    if os.environ.get("TMPDIR"):
        env["TMPDIR"] = os.environ["TMPDIR"]
    if registry_index is not None:
        env["A4B_REGISTRY_INDEX"] = str(registry_index)
    tax_dir = os.environ.get("A4B_TAXONOMY_DIR", "").strip()
    if tax_dir:
        env["A4B_TAXONOMY_DIR"] = tax_dir
    return env


@contextmanager
def _temp_cwd(path: Path) -> Iterator[None]:
    prev = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(prev)


@contextmanager
def _temp_env_var(name: str, value: str | None) -> Iterator[None]:
    if value is None:
        yield
        return
    prev = os.environ.get(name)
    os.environ[name] = value
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = prev


def _resolve_serve_python(serve_python: str | Path | None, active_release: Path | None) -> Path | None:
    if serve_python is not None and str(serve_python).strip():
        cand = Path(str(serve_python).strip())
        if not cand.is_file() or not os.access(cand, os.X_OK):
            raise IncrementalUpdateError(f"serve python not found or not executable: {cand}")
        return cand
    if active_release is not None:
        venv_py = active_release / "venv" / "bin" / "python"
        if venv_py.is_file() and os.access(venv_py, os.X_OK):
            return venv_py
    return None


def _resolve_reusable_venv(active_release: Path | None, serve_python: Path | None) -> Path | None:
    if active_release is not None:
        cur_venv = active_release / "venv"
        if cur_venv.exists():
            real_venv = cur_venv.resolve(strict=True)
            venv_py = real_venv / "bin" / "python"
            if real_venv.is_dir() and venv_py.is_file() and os.access(venv_py, os.X_OK):
                return real_venv
    if serve_python is not None and serve_python.parent.name == "bin":
        cand_venv = serve_python.parent.parent
        if (cand_venv / "pyvenv.cfg").is_file():
            return cand_venv.resolve(strict=True)
    return None


def _link_venv(stage_dir: Path, real_venv: Path) -> Path:
    dest = stage_dir / "venv"
    if dest.exists() or dest.is_symlink():
        raise IncrementalUpdateError(f"refusing to overwrite existing venv path: {dest}")
    os.symlink(str(real_venv), dest)
    return dest / "bin" / "python"


def _link_or_copy_file(src: Path, dst: Path) -> None:
    _refuse_symlink(src, src.name)
    _refuse_symlink(dst, dst.name)
    if not src.is_file():
        raise IncrementalUpdateError(f"required file missing: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    if src.stat().st_dev == dst.parent.stat().st_dev:
        os.link(src, dst)
    else:
        shutil.copyfile(src, dst)
        os.chmod(dst, 0o644)


def _same_interpreter(a: Path, b: Path) -> bool:
    try:
        return a.resolve(strict=True) == b.resolve(strict=True)
    except OSError:
        return False


def _python_can_import(py_bin: Path, module_name: str, *, env: dict[str, str], timeout: int) -> bool:
    if _same_interpreter(py_bin, Path(sys.executable)):
        return importlib.util.find_spec(module_name) is not None
    code = "import importlib.util, sys; raise SystemExit(0 if importlib.util.find_spec(sys.argv[1]) else 1)"
    try:
        proc = subprocess.run(
            [str(py_bin), "-P", "-c", code, module_name],
            env=env,
            capture_output=True,
            text=True,
            timeout=min(timeout, 30),
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _run_python_json_step(
    label: str,
    py_bin: Path,
    code: str,
    payload: dict[str, Any],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: int,
) -> dict[str, Any]:
    cmd = [str(py_bin), "-P", "-c", code]
    try:
        proc = subprocess.run(
            cmd,
            input=json.dumps(payload),
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise IncrementalUpdateError(f"step {label} timed out after {timeout}s") from exc
    except OSError as exc:
        raise IncrementalUpdateError(f"step {label} failed to launch: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        if len(detail) > 1200:
            detail = f"...{detail[-1200:]}"
        raise IncrementalUpdateError(f"step {label} failed (rc={proc.returncode}): {detail}")
    raw = proc.stdout.strip()
    if not raw:
        raise IncrementalUpdateError(f"step {label} produced empty output")
    last_line = raw.splitlines()[-1]
    parsed = _loads_strict_json(last_line, label)
    if not isinstance(parsed, dict):
        raise IncrementalUpdateError(f"step {label} returned non-object JSON")
    return parsed


def _other_slot(active_slot: str | None) -> str:
    return SERVE_SLOT_B if active_slot == SERVE_SLOT_A else SERVE_SLOT_A


def _slot_dir(state_dir: Path, slot_name: str) -> Path:
    if slot_name not in VALID_SERVE_SLOTS:
        raise IncrementalUpdateError(f"invalid serve slot name: {slot_name!r}")
    slots_root = _validate_real_dir(state_dir / SERVE_SLOTS_DIRNAME, SERVE_SLOTS_DIRNAME, must_exist=False)
    return _validate_real_dir(slots_root / slot_name, f"{SERVE_SLOTS_DIRNAME}/{slot_name}", must_exist=False)


def _assert_inactive_slot_safe(
    deploy_root: Path,
    inactive_slot_dir: Path,
    slot_name: str,
) -> None:
    """Refuse to touch an inactive slot whose SQLite inode matches live current/map/*."""
    for fname in (SERVE_MAP_DB_FILENAME, SERVE_FTS_DB_FILENAME):
        _refuse_db_symlinks(inactive_slot_dir / fname, f"{slot_name}/{fname}")

    current_link = deploy_root / "current"
    if not current_link.is_symlink():
        return
    try:
        live_dir = current_link.resolve(strict=True)
    except OSError:
        return
    if not live_dir.is_dir():
        return

    for fname in (SERVE_MAP_DB_FILENAME, SERVE_FTS_DB_FILENAME):
        live_path = live_dir / "map" / fname
        slot_path = inactive_slot_dir / fname
        if not live_path.exists() or not slot_path.exists():
            continue
        live_st = os.stat(live_path)
        slot_st = os.stat(slot_path)
        if (live_st.st_dev, live_st.st_ino) == (slot_st.st_dev, slot_st.st_ino):
            raise IncrementalUpdateError(
                f"refusing to mutate {slot_name}/{fname}: inode "
                f"({slot_st.st_dev}, {slot_st.st_ino}) matches live current/map/{fname}"
            )


def _probe_serve_db(
    sqlite3_mod: Any,
    map_db: Path,
    fts_db: Path,
    *,
    bundle_meta_path: Path | None = None,
) -> tuple[Path, Path | None, str] | None:
    """Return `(map_db, fts_db_or_none, commit)` if `map_db` is a valid serving SQLite DB."""
    if map_db.is_symlink() or not map_db.is_file() or map_db.stat().st_size <= 0:
        return None
    try:
        conn = sqlite3_mod.connect(f"{map_db.resolve(strict=True).as_uri()}?mode=ro&immutable=1", uri=True)
    except sqlite3_mod.Error:
        return None
    try:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if not _REQUIRED_SERVE_TABLES.issubset(tables):
            return None
        for tbl in tables:
            esc = tbl.replace('"', '""')
            cols = {str(r[1]).lower() for r in conn.execute(f'PRAGMA table_info("{esc}")').fetchall()}
            if "quote" in cols:
                return None
        meta_rows = conn.execute("SELECT build_commit FROM meta").fetchall()
        if len(meta_rows) != 1:
            return None
        meta_commit = str(meta_rows[0][0] or "").strip().lower()
        inc_last_commit = ""
        inc_seed_commit = ""
        if "_incremental_meta" in tables:
            for k, v in conn.execute("SELECT key, value FROM _incremental_meta WHERE key IN ('last_commit', 'seed_commit')"):
                val = str(v).strip().lower()
                if str(k) == "last_commit" and val:
                    inc_last_commit = val
                elif str(k) == "seed_commit" and val:
                    inc_seed_commit = val
    except sqlite3_mod.Error:
        return None
    finally:
        conn.close()

    commit = ""
    if bundle_meta_path is not None and bundle_meta_path.is_file() and not bundle_meta_path.is_symlink():
        try:
            bmeta = _loads_strict_json(bundle_meta_path.read_text(encoding="utf-8"), str(bundle_meta_path))
            if isinstance(bmeta, dict):
                cand = str(bmeta.get("build_commit") or "").strip().lower()
                if _COMMIT_PREFIX_RE.fullmatch(cand):
                    commit = cand
        except IncrementalUpdateError:
            pass
    if not commit:
        for cand in (inc_last_commit, meta_commit, inc_seed_commit):
            if _COMMIT_PREFIX_RE.fullmatch(cand):
                commit = cand
                break
    if not commit:
        return None

    fts_opt = fts_db if (fts_db.is_file() and not fts_db.is_symlink() and fts_db.stat().st_size > 0) else None
    return map_db, fts_opt, commit


def _probe_seed_source(sqlite3_mod: Any, active_release: Path | None) -> tuple[Path, Path | None, str] | None:
    """Return `(src_map_db, src_fts_db_or_none, seed_commit)` if `current/map/a4b_map.sqlite` is valid."""
    if active_release is None:
        return None
    return _probe_serve_db(
        sqlite3_mod,
        active_release / "map" / SERVE_MAP_DB_FILENAME,
        active_release / "map" / SERVE_FTS_DB_FILENAME,
        bundle_meta_path=active_release / "meta" / "bundle_meta.json",
    )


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
                    raise IncrementalUpdateError(
                        f"smoke server exited prematurely ({proc.returncode}): {stderr_txt[:400]}"
                    )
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
                except (OSError, http.client.HTTPException, ValueError, IncrementalUpdateError) as exc:
                    last_err = str(exc)
                finally:
                    if conn is not None:
                        conn.close()
                if time.monotonic() >= deadline:
                    raise IncrementalUpdateError(f"smoke check failed on 127.0.0.1:{smoke_port}/health: {last_err}")
                time.sleep(0.15)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


_SERVE_DB_SUBPROCESS_CODE = r"""
import json, sys
from pathlib import Path
from a4b.incremental_serve_db import IncrementalServeDB
from a4b.registry import Registry

p = json.loads(sys.stdin.read())
db = IncrementalServeDB(p["map_db"], p["fts_db"], repo_root=Path(p["data_repo_root"]))
reg = None
need_reg = p["op"] in ("bootstrap_streaming", "incremental") or (
    p["op"] == "seed" and (p.get("apply_delta") or p.get("upsert_dirs") or p.get("delete_ids"))
)
if need_reg:
    reg = Registry.load(Path(p["data_repo_root"]))

verif_dir = Path(p["verifications_dir"]) if p.get("verifications_dir") else None
papers_root = Path(p["papers_root"]) if p.get("papers_root") else None
views_dir = Path(p["views_dir"]) if p.get("views_dir") else None

if p["op"] == "seed":
    src_fts = Path(p["src_fts_db"]) if p.get("src_fts_db") else None
    out = {"seed": db.seed_from_existing(p["src_map_db"], seed_commit=p["seed_commit"], src_fts_db=src_fts)}
    if p.get("apply_delta"):
        out["delta"] = db.apply_paper_delta(
            upsert_paper_dirs=[Path(d) for d in p["upsert_dirs"]],
            delete_paper_ids=p["delete_ids"],
            registry=reg,
            build_commit=p["build_commit"],
            built_at=p["built_at"],
            verifications_dir=verif_dir,
            _papers_root=papers_root,
        )
elif p["op"] == "bootstrap_streaming":
    out = {
        "bootstrap": db.bootstrap_streaming(
            papers_root,
            registry=reg,
            build_commit=p["build_commit"],
            built_at=p["built_at"],
            views_dir=views_dir,
            verifications_dir=verif_dir,
        )
    }
elif p["op"] == "incremental":
    out = {
        "delta": db.apply_paper_delta(
            upsert_paper_dirs=[Path(d) for d in p["upsert_dirs"]],
            delete_paper_ids=p["delete_ids"],
            registry=reg,
            build_commit=p["build_commit"],
            built_at=p["built_at"],
            verifications_dir=verif_dir,
            _papers_root=papers_root,
        )
    }
elif p["op"] == "reuse":
    out = {}
else:
    raise ValueError(f"unknown serve db op: {p['op']!r}")

out["snapshot"] = db.snapshot_for_release(
    p["stage_map_dir"],
    link_in_place=True,
    compute_sha256=bool(p.get("compute_sha256", False)),
)
print(json.dumps(out))
"""

_THIN_SHELL_SUBPROCESS_CODE = r"""
import json, sys
from pathlib import Path
from a4b.server.shell_pages import build_thin_shell_site

p = json.loads(sys.stdin.read())
res = build_thin_shell_site(
    Path(p["repo_root"]),
    Path(p["map_db_path"]),
    Path(p["out_site_dir"]),
    reviews_db_path=Path(p["reviews_db_path"]) if p.get("reviews_db_path") else None,
    site_url=p["site_url"],
    github_repo=p["github_repo"],
)
print(json.dumps(res))
"""


def _select_server_python(
    *,
    serve_py: Path | None,
    python_bin: str | Path | None,
    code_repo_root: Path,
    registry_index: Path | None,
    timeout: int,
    label: str,
) -> Path:
    env = _subprocess_env(code_repo_root=code_repo_root, registry_index=registry_index)
    if serve_py is not None:
        return serve_py
    if python_bin is not None and str(python_bin).strip():
        py_cand = Path(str(python_bin).strip())
        if py_cand.is_file() and os.access(py_cand, os.X_OK) and _python_can_import(
            py_cand, "fastapi", env=env, timeout=timeout
        ):
            return py_cand
    if importlib.util.find_spec("fastapi") is not None:
        return Path(sys.executable)
    raise IncrementalUpdateError(
        f"cannot run {label}: no interpreter with fastapi available (pass --serve-python or ensure current/venv exists)"
    )


def _run_serve_db_update(
    *,
    serve_py: Path | None,
    python_bin: str | Path | None,
    code_repo_root: Path,
    data_repo_root: Path,
    repo_root: Path,
    work_serve_map_db: Path,
    work_serve_fts_db: Path,
    stage_map_dir: Path,
    op: str,
    build_commit: str,
    built_at: str,
    upsert_dirs: list[Path],
    delete_ids: list[str],
    registry_index: Path | None,
    views_dir: Path | None,
    timeout: int,
    src_map_db: Path | None = None,
    src_fts_db: Path | None = None,
    seed_commit: str = "",
    apply_delta: bool = False,
    compute_serve_sha256: bool = False,
) -> dict[str, Any]:
    papers_root = repo_root / "papers"
    verif_dir = repo_root / "trusted_verifications"
    chosen_py = _select_server_python(
        serve_py=serve_py,
        python_bin=python_bin,
        code_repo_root=code_repo_root,
        registry_index=registry_index,
        timeout=timeout,
        label="IncrementalServeDB",
    )
    payload: dict[str, Any] = {
        "op": op,
        "map_db": str(work_serve_map_db),
        "fts_db": str(work_serve_fts_db),
        "stage_map_dir": str(stage_map_dir),
        "data_repo_root": str(data_repo_root),
        "papers_root": str(papers_root) if papers_root.is_dir() else None,
        "verifications_dir": str(verif_dir) if verif_dir.is_dir() else None,
        "views_dir": str(views_dir) if views_dir is not None else None,
        "build_commit": build_commit,
        "built_at": built_at,
        "upsert_dirs": [str(p) for p in upsert_dirs],
        "delete_ids": list(delete_ids),
        "src_map_db": str(src_map_db) if src_map_db is not None else None,
        "src_fts_db": str(src_fts_db) if src_fts_db is not None else None,
        "seed_commit": seed_commit,
        "apply_delta": bool(apply_delta),
        "compute_sha256": bool(compute_serve_sha256),
    }

    if not _same_interpreter(chosen_py, Path(sys.executable)):
        env = _subprocess_env(code_repo_root=code_repo_root, registry_index=registry_index)
        return _run_python_json_step(
            f"serve-db:{op}",
            chosen_py,
            _SERVE_DB_SUBPROCESS_CODE,
            payload,
            cwd=repo_root,
            env=env,
            timeout=timeout,
        )

    from a4b.incremental_serve_db import IncrementalServeDB
    from a4b.registry import Registry

    with _temp_cwd(data_repo_root), _temp_env_var(
        "A4B_REGISTRY_INDEX", str(registry_index) if registry_index is not None else None
    ):
        db = IncrementalServeDB(work_serve_map_db, work_serve_fts_db, repo_root=data_repo_root)
        need_reg = op in ("bootstrap_streaming", "incremental") or (
            op == "seed" and (apply_delta or upsert_dirs or delete_ids)
        )
        reg = Registry.load(data_repo_root) if need_reg else None
        verif_opt = verif_dir if verif_dir.is_dir() else None
        papers_opt = papers_root if papers_root.is_dir() else None
        if op == "seed":
            if src_map_db is None:
                raise IncrementalUpdateError("seed operation requires src_map_db")
            out: dict[str, Any] = {
                "seed": db.seed_from_existing(src_map_db, seed_commit=seed_commit, src_fts_db=src_fts_db)
            }
            if apply_delta:
                if reg is None:
                    raise IncrementalUpdateError("seed delta requires loaded registry")
                out["delta"] = db.apply_paper_delta(
                    upsert_paper_dirs=upsert_dirs,
                    delete_paper_ids=delete_ids,
                    registry=reg,
                    build_commit=build_commit,
                    built_at=built_at,
                    verifications_dir=verif_opt,
                    _papers_root=papers_opt,
                )
        elif op == "bootstrap_streaming":
            if reg is None or papers_opt is None:
                raise IncrementalUpdateError("bootstrap_streaming requires registry and papers directory")
            out = {
                "bootstrap": db.bootstrap_streaming(
                    papers_opt,
                    registry=reg,
                    build_commit=build_commit,
                    built_at=built_at,
                    views_dir=views_dir,
                    verifications_dir=verif_opt,
                )
            }
        elif op == "incremental":
            if reg is None:
                raise IncrementalUpdateError("incremental update requires loaded registry")
            out = {
                "delta": db.apply_paper_delta(
                    upsert_paper_dirs=upsert_dirs,
                    delete_paper_ids=delete_ids,
                    registry=reg,
                    build_commit=build_commit,
                    built_at=built_at,
                    verifications_dir=verif_opt,
                    _papers_root=papers_opt,
                )
            }
        elif op == "reuse":
            out = {}
        else:
            raise IncrementalUpdateError(f"unknown serve db op: {op!r}")
        out["snapshot"] = db.snapshot_for_release(
            stage_map_dir,
            link_in_place=True,
            compute_sha256=bool(compute_serve_sha256),
        )
        return out


def _run_build_thin_shell(
    *,
    serve_py: Path | None,
    python_bin: str | Path | None,
    code_repo_root: Path,
    repo_root: Path,
    map_db_path: Path,
    reviews_db_path: Path | None,
    out_site_dir: Path,
    site_url: str,
    github_repo: str,
    registry_index: Path | None,
    timeout: int,
) -> dict[str, Any]:
    chosen_py = _select_server_python(
        serve_py=serve_py,
        python_bin=python_bin,
        code_repo_root=code_repo_root,
        registry_index=registry_index,
        timeout=timeout,
        label="thin shell site",
    )
    if not _same_interpreter(chosen_py, Path(sys.executable)):
        env = _subprocess_env(code_repo_root=code_repo_root, registry_index=registry_index)
        return _run_python_json_step(
            "build-thin-shell",
            chosen_py,
            _THIN_SHELL_SUBPROCESS_CODE,
            {
                "repo_root": str(repo_root),
                "map_db_path": str(map_db_path),
                "out_site_dir": str(out_site_dir),
                "reviews_db_path": str(reviews_db_path) if reviews_db_path is not None else None,
                "site_url": site_url,
                "github_repo": github_repo,
            },
            cwd=repo_root,
            env=env,
            timeout=timeout,
        )

    from a4b.server.shell_pages import build_thin_shell_site

    with _temp_cwd(repo_root):
        return build_thin_shell_site(
            repo_root,
            map_db_path,
            out_site_dir,
            reviews_db_path=reviews_db_path,
            site_url=site_url,
            github_repo=github_repo,
        )


def _git_is_ancestor(repo_root: Path, ancestor: str, desc: str, *, timeout: int) -> bool:
    proc = _run_git(repo_root, ["merge-base", "--is-ancestor", ancestor, desc], timeout=timeout)
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    err = proc.stderr.strip() or proc.stdout.strip() or f"rc={proc.returncode}"
    raise IncrementalUpdateError(f"git merge-base --is-ancestor failed: {err[:400]}")


def _git_diff_name_status(repo_root: Path, base_sha: str, head_sha: str, *, timeout: int) -> list[tuple[str, str]]:
    proc = _run_git(
        repo_root,
        ["diff", "--name-status", "--no-renames", "-z", f"{base_sha}..{head_sha}"],
        timeout=timeout,
        binary=True,
    )
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", errors="replace").strip() or f"rc={proc.returncode}"
        raise IncrementalUpdateError(f"git diff --name-status failed: {err[:400]}")
    raw = proc.stdout
    if not raw:
        return []
    tokens = [tok.decode("utf-8", errors="strict") for tok in raw.split(b"\0") if tok]
    if len(tokens) % 2 != 0:
        raise IncrementalUpdateError("malformed git diff --name-status -z output")
    return [(tokens[i], tokens[i + 1]) for i in range(0, len(tokens), 2)]


def _normalize_rel_path(rel_path: str) -> str:
    clean = rel_path.replace("\\", "/")
    if not clean or clean.startswith("/"):
        raise IncrementalUpdateError(f"unsafe relative path in git delta: {rel_path!r}")
    parts = clean.split("/")
    if any(p in {"", ".", ".."} for p in parts):
        raise IncrementalUpdateError(f"unsafe segment in git delta path: {rel_path!r}")
    return clean


def classify_git_delta(repo_root: Path, entries: list[tuple[str, str]]) -> DeltaClassification:
    """Classify git `(status, rel_path)` changes into data-only store deltas vs full-build fallback."""
    non_data: set[str] = set()
    touched_papers: dict[str, str] = {}
    changed_reviews: set[str] = set()
    deleted_reviews: set[str] = set()
    touched_verifs: set[str] = set()

    for status, raw_path in entries:
        rel = _normalize_rel_path(raw_path)
        parts = rel.split("/")
        top = parts[0]
        if top not in _ALLOWED_TOP_DIRS:
            non_data.add(rel)
            continue
        is_delete = status.startswith("D")

        if top == "papers":
            if len(parts) < 4:
                continue
            bucket, paper_id = parts[1], parts[2]
            sub = parts[3:]
            if sub[0] == "reviews" and len(sub) == 2 and sub[1].endswith(".yaml"):
                if is_delete:
                    deleted_reviews.add(rel)
                else:
                    changed_reviews.add(rel)
                continue
            if len(sub) == 1 and sub[0] in _PAPER_DATA_FILENAMES:
                touched_papers[paper_id] = f"papers/{bucket}/{paper_id}"
            continue

        if top == "reviews":
            if rel.endswith(".yaml"):
                if is_delete:
                    deleted_reviews.add(rel)
                else:
                    changed_reviews.add(rel)
            continue

        if top == "trusted_verifications":
            if len(parts) == 2 and parts[1].endswith(".claims.json"):
                paper_id = parts[1][: -len(".claims.json")]
                if paper_id:
                    touched_verifs.add(paper_id)
            continue

    changed_paper_dirs: list[tuple[str, str]] = []
    deleted_paper_ids: list[str] = []
    for paper_id in sorted(touched_papers):
        rel_dir = touched_papers[paper_id]
        abs_dir = repo_root / rel_dir
        _refuse_symlink(abs_dir, f"paper directory {rel_dir}")
        claims_path = abs_dir / "claims.yaml"
        paper_path = abs_dir / "paper.yaml"
        if abs_dir.is_dir() and (claims_path.exists() or claims_path.is_symlink()) and (
            paper_path.exists() or paper_path.is_symlink()
        ):
            changed_paper_dirs.append((paper_id, rel_dir))
        else:
            deleted_paper_ids.append(paper_id)

    deleted_review_set = deleted_reviews - changed_reviews
    changed_verif_ids: list[str] = []
    deleted_verif_ids: list[str] = []
    for paper_id in sorted(touched_verifs):
        vpath = repo_root / "trusted_verifications" / f"{paper_id}.claims.json"
        _refuse_symlink(vpath, f"verification artifact {paper_id}")
        if vpath.exists():
            changed_verif_ids.append(paper_id)
        else:
            deleted_verif_ids.append(paper_id)

    return DeltaClassification(
        data_only=not non_data,
        non_data_paths=tuple(sorted(non_data)),
        changed_paper_dirs=tuple(changed_paper_dirs),
        deleted_paper_ids=tuple(sorted(deleted_paper_ids)),
        changed_review_paths=tuple(sorted(changed_reviews)),
        deleted_review_paths=tuple(sorted(deleted_review_set)),
        changed_verif_paper_ids=tuple(sorted(changed_verif_ids)),
        deleted_verif_paper_ids=tuple(sorted(deleted_verif_ids)),
    )


def _slugify_label(value: str) -> str:
    slug = _SLUG_BAD_RE.sub("-", value.strip().lower()).strip("-")
    return slug or "unnamed"


def _qualify_claim_id(paper_id: str, claim_id: str) -> str:
    return claim_id if claim_id.startswith(f"{paper_id}.") else f"{paper_id}.{claim_id}"


def _strip_forbidden_fields(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: _strip_forbidden_fields(v)
            for k, v in value.items()
            if k not in _FORBIDDEN_CLAIM_FIELDS
        }
    if isinstance(value, list):
        return [_strip_forbidden_fields(v) for v in value]
    return value


def _endpoint_to_node(
    paper_id: str,
    endpoint: Any,
    field_name: str,
    claim_id: str,
) -> tuple[str, str | None, bool, Any, dict[str, Any] | None]:
    if not isinstance(endpoint, dict):
        raise IncrementalUpdateError(f"claim {claim_id!r}: {field_name} must be a mapping")
    end_meta: dict[str, Any] | None = None
    target_obj = endpoint
    if "kind" not in endpoint and isinstance(endpoint.get("entity"), dict):
        target_obj = endpoint["entity"]
        end_meta = _strip_forbidden_fields(endpoint)
        end_meta.pop("entity", None)
    kind = target_obj.get("kind")
    if not isinstance(kind, str) or not kind.strip():
        raise IncrementalUpdateError(f"claim {claim_id!r}: {field_name}.kind must be a non-empty string")
    kind_clean = kind.strip()
    raw_id = target_obj.get("id")
    label_raw = target_obj.get("label")
    label = label_raw.strip() if isinstance(label_raw, str) and label_raw.strip() else None
    form = _strip_forbidden_fields(target_obj["form"]) if target_obj.get("form") is not None else None
    if isinstance(raw_id, str) and raw_id.strip():
        return f"{kind_clean}:{raw_id.strip()}", label, True, form, end_meta
    slug = _slugify_label(label or kind_clean)
    return f"{paper_id}:{kind_clean}:{slug}", label, False, form, end_meta


def _load_contexts_map(paper_dir: Path, safe_yaml_load: Any) -> dict[str, dict[str, Any]]:
    exp_path = paper_dir / "experiments.yaml"
    _refuse_symlink(exp_path, f"experiments.yaml in {paper_dir.name}")
    if not exp_path.exists():
        return {}
    raw = _read_regular_bytes(exp_path, str(exp_path), max_bytes=_MAX_YAML_BYTES)
    doc = safe_yaml_load(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise IncrementalUpdateError(f"{exp_path}: expected YAML mapping")
    out: dict[str, dict[str, Any]] = {}
    for item in doc.get("contexts") or []:
        if not isinstance(item, dict):
            continue
        ctx_id = item.get("context_id")
        if isinstance(ctx_id, str) and ctx_id.strip():
            cleaned = _strip_forbidden_fields(item)
            cleaned.pop("context_id", None)
            out[ctx_id.strip()] = cleaned
    return out


def _parse_paper_folder(
    paper_dir: Path,
    expected_paper_id: str,
    safe_yaml_load: Any,
) -> tuple[dict[str, Any], set[str], bytes]:
    _validate_real_dir(paper_dir, f"paper directory {expected_paper_id}")
    paper_raw = _read_regular_bytes(paper_dir / "paper.yaml", f"{expected_paper_id}/paper.yaml", max_bytes=_MAX_YAML_BYTES)
    claims_raw = _read_regular_bytes(paper_dir / "claims.yaml", f"{expected_paper_id}/claims.yaml", max_bytes=_MAX_YAML_BYTES)
    paper_doc = safe_yaml_load(paper_raw.decode("utf-8"))
    claims_doc = safe_yaml_load(claims_raw.decode("utf-8"))
    if not isinstance(paper_doc, dict):
        raise IncrementalUpdateError(f"{paper_dir / 'paper.yaml'}: expected YAML mapping")
    if not isinstance(claims_doc, dict) or not isinstance(claims_doc.get("claims"), list):
        raise IncrementalUpdateError(f"{paper_dir / 'claims.yaml'}: expected mapping with claims list")

    paper_id = str(paper_doc.get("paper_id") or "").strip()
    if not paper_id:
        raise IncrementalUpdateError(f"{paper_dir / 'paper.yaml'}: missing paper_id")
    if paper_id != expected_paper_id:
        raise IncrementalUpdateError(
            f"{paper_dir / 'paper.yaml'}: paper_id {paper_id!r} does not match folder {expected_paper_id!r}"
        )

    year_raw = paper_doc.get("year")
    if year_raw is not None and (isinstance(year_raw, bool) or not isinstance(year_raw, int)):
        raise IncrementalUpdateError(f"{paper_dir / 'paper.yaml'}: year must be an integer or null")

    contexts = _load_contexts_map(paper_dir, safe_yaml_load)
    claims_out: list[dict[str, Any]] = []
    real_claim_ids: set[str] = set()
    for idx, cl in enumerate(claims_doc["claims"]):
        if not isinstance(cl, dict):
            raise IncrementalUpdateError(f"{paper_dir / 'claims.yaml'}: claims[{idx}] must be a mapping")
        raw_claim_id = str(cl.get("claim_id") or "").strip()
        if not raw_claim_id:
            raise IncrementalUpdateError(f"{paper_dir / 'claims.yaml'}: claims[{idx}] missing claim_id")
        claim_id = _qualify_claim_id(paper_id, raw_claim_id)
        real_claim_ids.add(raw_claim_id)
        real_claim_ids.add(claim_id)
        if cl.get("claim_kind") == "method_performance":
            continue

        src_id, src_label, src_reg, src_form, src_end = _endpoint_to_node(paper_id, cl.get("subject"), "subject", claim_id)
        tgt_id, tgt_label, tgt_reg, tgt_form, tgt_end = _endpoint_to_node(paper_id, cl.get("object"), "object", claim_id)

        family = str(cl.get("predicate_family") or cl.get("predicate") or "").strip()
        if not family:
            raise IncrementalUpdateError(f"{paper_dir / 'claims.yaml'}: claim {claim_id!r} missing predicate")
        direction = str(cl.get("direction") or "not_stated").strip() or "not_stated"
        claim_type = str(cl.get("claim_type") or "finding").strip() or "finding"
        sig_raw = cl.get("significance")
        significance = str(sig_raw).strip() if sig_raw is not None and str(sig_raw).strip() else None

        ctx: dict[str, Any] = {}
        ctx_id = cl.get("context_id")
        if isinstance(ctx_id, str) and ctx_id.strip() in contexts:
            ctx = contexts[ctx_id.strip()]
        elif isinstance(cl.get("context"), dict):
            ctx = _strip_forbidden_fields(cl["context"])

        entry: dict[str, Any] = {
            "claim_id": claim_id,
            "source": src_id,
            "target": tgt_id,
            "source_has_registry_id": src_reg,
            "target_has_registry_id": tgt_reg,
            "predicate_family": family,
            "direction": direction,
            "claim_type": claim_type,
            "significance": significance,
            "context": ctx,
        }
        if src_label is not None:
            entry["source_label"] = src_label
        if tgt_label is not None:
            entry["target_label"] = tgt_label
        if src_form is not None:
            entry["source_form"] = src_form
        if tgt_form is not None:
            entry["target_form"] = tgt_form
        if src_end is not None:
            entry["source_end"] = src_end
        if tgt_end is not None:
            entry["target_end"] = tgt_end
        if isinstance(cl.get("comparison"), dict):
            entry["comparison"] = _strip_forbidden_fields(cl["comparison"])
        if isinstance(cl.get("conditions"), list):
            entry["conditions"] = _strip_forbidden_fields(cl["conditions"])
        if isinstance(cl.get("link_key"), str) and cl["link_key"].strip():
            entry["link_key"] = cl["link_key"].strip()
        claims_out.append(entry)

    return {"paper_id": paper_id, "year": year_raw, "claims": claims_out}, real_claim_ids, claims_raw


def _parse_review_file(
    repo_root: Path,
    rel_path: str,
    *,
    safe_yaml_load: Any,
    claims_content_sha256: Any,
    ClaimsHashError: type[Exception],
    ReviewRecord: Any,
    make_reviewer_key: Any,
    paper_claims_cache: dict[str, tuple[set[str], bytes] | None],
) -> tuple[str, str, list[Any]]:
    review_path = repo_root / rel_path
    raw = _read_regular_bytes(review_path, rel_path, max_bytes=_MAX_REVIEW_BYTES)
    doc = safe_yaml_load(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise IncrementalUpdateError(f"{rel_path}: review YAML must be a mapping")
    paper_id = str(doc.get("paper_id") or "").strip()
    if not paper_id:
        raise IncrementalUpdateError(f"{rel_path}: missing paper_id")
    prov = doc.get("provenance")
    if not isinstance(prov, dict):
        raise IncrementalUpdateError(f"{rel_path}: missing provenance mapping")
    reviewer = str(prov.get("reviewer") or "").strip()
    if not reviewer:
        raise IncrementalUpdateError(f"{rel_path}: missing provenance.reviewer")
    reviewer_id_raw = prov.get("reviewer_id")
    reviewer_id = reviewer_id_raw if isinstance(reviewer_id_raw, int) and not isinstance(reviewer_id_raw, bool) else None
    verdicts = doc.get("verdicts")
    if not isinstance(verdicts, list) or not verdicts:
        raise IncrementalUpdateError(f"{rel_path}: verdicts must be a non-empty list")

    claims_info = paper_claims_cache.get(paper_id)
    if paper_id not in paper_claims_cache:
        claims_info = _find_paper_claims_info(repo_root, paper_id, safe_yaml_load)
        paper_claims_cache[paper_id] = claims_info

    is_current = False
    real_ids: set[str] | None = None
    if claims_info is not None:
        real_ids, claims_raw = claims_info
        c_sha = doc.get("claims_content_sha256")
        raw_sha = doc.get("claims_sha256")
        if isinstance(c_sha, str) and _HEX64_RE.fullmatch(c_sha):
            try:
                is_current = claims_content_sha256(claims_raw) == c_sha
            except ClaimsHashError:
                is_current = False
        elif isinstance(raw_sha, str) and _HEX64_RE.fullmatch(raw_sha):
            is_current = hashlib.sha256(claims_raw).hexdigest() == raw_sha

    claims_key = (
        str(doc.get("claims_content_sha256") or doc.get("claims_sha256") or "current").strip()
        or "current"
    )

    caught_plant = True
    real_verdicts: list[dict[str, Any]] = []
    for item in verdicts:
        if not isinstance(item, dict):
            raise IncrementalUpdateError(f"{rel_path}: verdict entry must be a mapping")
        cid = str(item.get("claim_id") or "").strip()
        if not cid:
            raise IncrementalUpdateError(f"{rel_path}: verdict missing claim_id")
        if real_ids is not None and cid not in real_ids:
            caught_plant = item.get("verdict") == "conflicts"
        else:
            real_verdicts.append(item)

    if not real_verdicts and real_ids is not None:
        real_verdicts = [v for v in verdicts if isinstance(v, dict)]

    records: list[Any] = []
    for item in real_verdicts:
        cid = str(item["claim_id"]).strip()
        verdict = str(item.get("verdict") or "").strip()
        overclaim = bool(item.get("overclaim", False))
        data_supports_raw = item.get("data_supports")
        data_supports = str(data_supports_raw) if data_supports_raw is not None else None
        records.append(
            ReviewRecord(
                paper_id=paper_id,
                claim_id=cid,
                reviewer=reviewer,
                reviewer_id=reviewer_id,
                claims_key=claims_key,
                verdict=verdict,
                overclaim=overclaim,
                data_supports=data_supports,
                caught_plant=caught_plant,
                is_current=is_current,
            )
        )
    return paper_id, make_reviewer_key(reviewer, reviewer_id), records


def _find_paper_claims_info(
    repo_root: Path,
    paper_id: str,
    safe_yaml_load: Any,
) -> tuple[set[str], bytes] | None:
    papers_root = repo_root / "papers"
    if not papers_root.is_dir():
        return None
    candidates: list[Path] = []
    if len(paper_id) >= 7:
        bucket_dir = papers_root / paper_id[:7]
        paper_dir = bucket_dir / paper_id
        direct = paper_dir / "claims.yaml"
        if bucket_dir.is_symlink():
            _refuse_symlink(bucket_dir, f"paper bucket for {paper_id}")
        if paper_dir.is_symlink():
            _refuse_symlink(paper_dir, f"paper directory for {paper_id}")
        if direct.is_symlink():
            _refuse_symlink(direct, f"claims.yaml for {paper_id}")
        if direct.is_file():
            candidates = [direct]
    if not candidates:
        candidates = sorted(papers_root.glob(f"*/{paper_id}/claims.yaml"))
    for claims_path in candidates:
        _refuse_symlink(claims_path, f"claims.yaml for {paper_id}")
        raw = _read_regular_bytes(claims_path, str(claims_path), max_bytes=_MAX_YAML_BYTES)
        doc = safe_yaml_load(raw.decode("utf-8"))
        if isinstance(doc, dict) and isinstance(doc.get("claims"), list):
            cids: set[str] = set()
            for c in doc["claims"]:
                if isinstance(c, dict) and c.get("claim_id"):
                    raw_cid = str(c["claim_id"]).strip()
                    if raw_cid:
                        cids.add(raw_cid)
                        cids.add(_qualify_claim_id(paper_id, raw_cid))
            return cids, raw
    return None


def _parse_verification_file(
    repo_root: Path,
    paper_id: str,
    VerificationRecord: Any,
) -> list[Any]:
    vpath = repo_root / "trusted_verifications" / f"{paper_id}.claims.json"
    raw = _read_regular_bytes(vpath, f"trusted_verifications/{paper_id}.claims.json", max_bytes=_MAX_VERIF_BYTES)
    doc = _loads_strict_json(raw.decode("utf-8"), str(vpath))
    if not isinstance(doc, dict):
        raise IncrementalUpdateError(f"{vpath}: expected JSON object")
    doc_pid = str(doc.get("paper_id") or "").strip()
    if doc_pid != paper_id:
        raise IncrementalUpdateError(f"{vpath}: paper_id {doc_pid!r} does not match {paper_id!r}")
    content_sha = doc.get("claims_content_sha256")
    if content_sha is not None and (not isinstance(content_sha, str) or not _HEX64_RE.fullmatch(content_sha)):
        raise IncrementalUpdateError(f"{vpath}: invalid claims_content_sha256 {content_sha!r}")
    claims_map = doc.get("claims")
    if not isinstance(claims_map, dict):
        raise IncrementalUpdateError(f"{vpath}: missing claims mapping")

    records: list[Any] = []
    for raw_cid, rec in sorted(claims_map.items()):
        if not isinstance(rec, dict):
            raise IncrementalUpdateError(f"{vpath}: claims[{raw_cid!r}] must be an object")
        cid = str(raw_cid).strip()
        if not cid:
            raise IncrementalUpdateError(f"{vpath}: empty claim_id in claims mapping")
        raw_status = str(rec.get("status") or "unverified").strip()
        base_status = "machine_verified" if raw_status == "machine_verified" else "unverified"
        records.append(
            VerificationRecord(
                paper_id=paper_id,
                claim_id=cid,
                status=base_status,
                machine_verified=(base_status == "machine_verified"),
                claims_content_sha256=content_sha,
            )
        )
    return records


def _discover_full_corpus(repo_root: Path) -> tuple[list[tuple[str, str]], list[str], list[str]]:
    papers_root = _validate_real_dir(repo_root / "papers", "papers directory")
    paper_dirs: list[tuple[str, str]] = []
    review_paths: list[str] = []
    for bucket in sorted(papers_root.iterdir()):
        if bucket.name.startswith(".") or not bucket.is_dir() or bucket.is_symlink():
            continue
        for pdir in sorted(bucket.iterdir()):
            if pdir.name.startswith(".") or not pdir.is_dir() or pdir.is_symlink():
                continue
            if (pdir / "paper.yaml").is_file() and (pdir / "claims.yaml").is_file():
                paper_dirs.append((pdir.name, f"papers/{bucket.name}/{pdir.name}"))
            rev_dir = pdir / "reviews"
            if rev_dir.is_dir() and not rev_dir.is_symlink():
                for rf in sorted(rev_dir.glob("*.yaml")):
                    if not rf.is_symlink() and rf.is_file():
                        review_paths.append(rf.relative_to(repo_root).as_posix())

    top_reviews = repo_root / "reviews"
    if top_reviews.is_dir() and not top_reviews.is_symlink():
        for rf in sorted(top_reviews.rglob("*.yaml")):
            if not rf.is_symlink() and rf.is_file():
                review_paths.append(rf.relative_to(repo_root).as_posix())

    verif_ids: list[str] = []
    verif_dir = repo_root / "trusted_verifications"
    if verif_dir.is_dir() and not verif_dir.is_symlink():
        for vf in sorted(verif_dir.glob("*.claims.json")):
            if not vf.is_symlink() and vf.is_file():
                pid = vf.name[: -len(".claims.json")]
                if pid:
                    verif_ids.append(pid)

    return paper_dirs, sorted(set(review_paths)), sorted(set(verif_ids))


def _deleted_review_target(rel_path: str) -> tuple[str, str] | None:
    parts = rel_path.split("/")
    if len(parts) == 5 and parts[0] == "papers" and parts[3] == "reviews" and parts[4].endswith(".yaml"):
        return parts[2], parts[4][: -len(".yaml")].casefold()
    if len(parts) == 3 and parts[0] == "reviews" and parts[2].endswith(".yaml"):
        return parts[1], parts[2][: -len(".yaml")].casefold()
    return None


def _collect_existing_map_refs(
    sqlite3_mod: Any,
    map_db: Path,
    paper_ids: list[str],
) -> tuple[set[str], set[str], set[str]]:
    if not paper_ids or not map_db.is_file():
        return set(), set(), set()
    conn = sqlite3_mod.connect(str(map_db))
    try:
        bundles: set[str] = set()
        noform_keys: set[str] = set()
        nodes: set[str] = set()
        for i in range(0, len(paper_ids), _IN_CHUNK_SIZE):
            chunk = paper_ids[i : i + _IN_CHUNK_SIZE]
            ph = ",".join("?" for _ in chunk)
            for b_id, nf_key, src_id, tgt_id in conn.execute(
                f"SELECT bundle_id, noform_key, source_node_id, target_node_id FROM claims WHERE paper_id IN ({ph})",
                chunk,
            ):
                bundles.add(str(b_id))
                noform_keys.add(str(nf_key))
                nodes.add(str(src_id))
                nodes.add(str(tgt_id))
        return bundles, noform_keys, nodes
    finally:
        conn.close()


def _sync_layout_from_map(
    sqlite3_mod: Any,
    map_db: Path,
    layout_store: Any,
    LayoutNode: Any,
    LayoutEdge: Any,
    *,
    full_sync: bool,
    touched_bundle_ids: set[str],
    touched_noform_keys: set[str],
    touched_node_ids: set[str],
) -> None:
    conn = sqlite3_mod.connect(str(map_db))
    try:
        if full_sync:
            node_rows = conn.execute(
                "SELECT node_id, kind, label, paper_count, claim_count, open_question_count, degree FROM nodes ORDER BY node_id"
            ).fetchall()
            edge_rows = conn.execute(
                "SELECT bundle_id, source_node_id, target_node_id, predicate_family, paper_count, "
                "claim_count, directions_agree, form_discordant, modality_discordant FROM cross_paper_edges ORDER BY bundle_id"
            ).fetchall()
            del_nodes: list[str] = []
            del_edges: list[str] = []
        else:
            all_bundles = set(touched_bundle_ids)
            nf_list = sorted(touched_noform_keys)
            for i in range(0, len(nf_list), _IN_CHUNK_SIZE):
                chunk = nf_list[i : i + _IN_CHUNK_SIZE]
                ph = ",".join("?" for _ in chunk)
                for (b_id,) in conn.execute(
                    f"SELECT bundle_id FROM cross_paper_edges WHERE noform_key IN ({ph})",
                    chunk,
                ):
                    all_bundles.add(str(b_id))

            node_rows = []
            node_list = sorted(touched_node_ids)
            for i in range(0, len(node_list), _IN_CHUNK_SIZE):
                chunk = node_list[i : i + _IN_CHUNK_SIZE]
                ph = ",".join("?" for _ in chunk)
                node_rows.extend(
                    conn.execute(
                        f"SELECT node_id, kind, label, paper_count, claim_count, open_question_count, degree "
                        f"FROM nodes WHERE node_id IN ({ph}) ORDER BY node_id",
                        chunk,
                    ).fetchall()
                )

            edge_rows = []
            bundle_list = sorted(all_bundles)
            for i in range(0, len(bundle_list), _IN_CHUNK_SIZE):
                chunk = bundle_list[i : i + _IN_CHUNK_SIZE]
                ph = ",".join("?" for _ in chunk)
                edge_rows.extend(
                    conn.execute(
                        f"SELECT bundle_id, source_node_id, target_node_id, predicate_family, paper_count, "
                        f"claim_count, directions_agree, form_discordant, modality_discordant "
                        f"FROM cross_paper_edges WHERE bundle_id IN ({ph}) ORDER BY bundle_id",
                        chunk,
                    ).fetchall()
                )

            surviving_nodes = {str(r[0]) for r in node_rows}
            surviving_edges = {str(r[0]) for r in edge_rows}
            del_nodes = sorted(touched_node_ids - surviving_nodes)
            del_edges = sorted(all_bundles - surviving_edges)
    finally:
        conn.close()

    upsert_nodes = [
        LayoutNode(
            node_id=str(nid),
            kind=str(kind),
            label=str(label) if label is not None else None,
            meta={
                "paper_count": int(pc),
                "claim_count": int(cc),
                "open_question_count": int(oq),
                "degree": int(deg),
            },
        )
        for nid, kind, label, pc, cc, oq, deg in node_rows
    ]
    upsert_edges = [
        LayoutEdge(
            edge_id=str(eid),
            source_id=str(src),
            target_id=str(tgt),
            kind=str(kind),
            weight=float(max(int(pc), 1)),
            meta={
                "paper_count": int(pc),
                "claim_count": int(cc),
                "directions_agree": bool(d_agree),
                "form_discordant": bool(f_disc),
                "modality_discordant": bool(m_disc),
            },
        )
        for eid, src, tgt, kind, pc, cc, d_agree, f_disc, m_disc in edge_rows
    ]
    if upsert_nodes or upsert_edges or del_nodes or del_edges:
        layout_store.apply_layout_batch(
            upsert_nodes=upsert_nodes,
            upsert_edges=upsert_edges,
            delete_node_ids=del_nodes,
            delete_edge_ids=del_edges,
        )


def _snapshot_sqlite(sqlite3_mod: Any, src_db: Path, dst_db: Path) -> str:
    """Create a WAL-consistent rollback-journal snapshot via SQLite backup API + atomic replace."""
    _refuse_db_symlinks(src_db, f"source db {src_db.name}")
    _refuse_symlink(dst_db, f"snapshot db {dst_db.name}")
    if not src_db.is_file():
        raise IncrementalUpdateError(f"source database missing: {src_db}")
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst_db.name}.", suffix=".tmp", dir=dst_db.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    src_conn = None
    dst_conn = None
    try:
        src_conn = sqlite3_mod.connect(str(src_db))
        dst_conn = sqlite3_mod.connect(str(tmp_path))
        src_conn.backup(dst_conn)
        dst_conn.execute("PRAGMA journal_mode = DELETE")
        dst_conn.commit()
        dst_conn.close()
        dst_conn = None
        src_conn.close()
        src_conn = None
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, dst_db)
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    digest = _sha256_file(dst_db)
    _atomic_write_text(Path(f"{dst_db}.sha256"), f"{digest}  {dst_db.name}\n", mode=0o644)
    return digest


def _snapshot_tiles(src_dir: Path, dst_dir: Path) -> int:
    _validate_real_dir(src_dir, "tiles directory")
    _refuse_symlink(dst_dir, "snapshot tiles directory")
    dst_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(dst_dir, 0o755)
    same_dev = src_dir.stat().st_dev == dst_dir.stat().st_dev
    count = 0
    for root, dirs, files in os.walk(src_dir, followlinks=False):
        root_path = Path(root)
        for dname in list(dirs):
            _refuse_symlink(root_path / dname, f"tile subdir {dname}")
        rel_root = root_path.relative_to(src_dir)
        out_root = dst_dir / rel_root
        out_root.mkdir(parents=True, exist_ok=True)
        os.chmod(out_root, 0o755)
        for fname in sorted(files):
            src_file = root_path / fname
            _refuse_symlink(src_file, f"tile file {fname}")
            dst_file = out_root / fname
            if same_dev:
                os.link(src_file, dst_file)
            else:
                shutil.copyfile(src_file, dst_file)
                os.chmod(dst_file, 0o644)
            count += 1
    return count


def _verify_sha256_sidecar(db_path: Path) -> str:
    sha_path = Path(f"{db_path}.sha256")
    _refuse_symlink(db_path, db_path.name)
    _refuse_symlink(sha_path, sha_path.name)
    if not db_path.is_file() or db_path.stat().st_size <= 0:
        raise IncrementalUpdateError(f"smoke validation failed: {db_path.name} missing or empty")
    if not sha_path.is_file() or sha_path.stat().st_size <= 0:
        raise IncrementalUpdateError(f"smoke validation failed: {sha_path.name} missing or empty")
    tokens = sha_path.read_text(encoding="utf-8").strip().split()
    if not tokens or not _HEX64_RE.fullmatch(tokens[0].lower()):
        raise IncrementalUpdateError(f"smoke validation failed: malformed {sha_path.name}")
    actual = _sha256_file(db_path)
    if actual != tokens[0].lower():
        raise IncrementalUpdateError(f"smoke validation failed: {db_path.name} sha256 mismatch")
    return actual


def _validate_stage_release(
    sqlite3_mod: Any,
    stage_dir: Path,
    head_commit: str,
    generation: int,
    *,
    compute_serve_sha256: bool = False,
) -> dict[str, Any]:
    map_db = stage_dir / MAP_DB_FILENAME
    rev_db = stage_dir / REVIEWS_DB_FILENAME
    lay_db = stage_dir / LAYOUT_DB_FILENAME
    tiles_dir = stage_dir / TILES_DIRNAME

    map_sha = _verify_sha256_sidecar(map_db)
    rev_sha = _verify_sha256_sidecar(rev_db)
    lay_sha = _verify_sha256_sidecar(lay_db)

    # 1. Map store validation.
    conn = sqlite3_mod.connect(f"{map_db.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        missing = sorted(_REQUIRED_MAP_TABLES - tables)
        if missing:
            raise IncrementalUpdateError(f"smoke validation failed: map DB missing tables {missing}")
        claim_cols = {str(r[1]).lower() for r in conn.execute("PRAGMA table_info(claims)").fetchall()}
        forbidden = sorted(_FORBIDDEN_CLAIM_COLS & claim_cols)
        if forbidden:
            raise IncrementalUpdateError(f"smoke validation failed: map claims contains forbidden columns {forbidden}")
        meta_rows = conn.execute(
            "SELECT schema_version, paper_count, claim_count, node_count, bundle_count FROM meta"
        ).fetchall()
        if len(meta_rows) != 1:
            raise IncrementalUpdateError(f"smoke validation failed: expected 1 meta row in map DB, got {len(meta_rows)}")
        m_ver, m_papers, m_claims, m_nodes, m_edges = meta_rows[0]
        if str(m_ver) != MAP_SCHEMA_VERSION:
            raise IncrementalUpdateError(f"smoke validation failed: map schema_version {m_ver!r} != {MAP_SCHEMA_VERSION!r}")
        if int(m_papers) <= 0 or int(m_claims) <= 0 or int(m_nodes) <= 0:
            raise IncrementalUpdateError(
                f"smoke validation failed: non-empty counts required in map DB "
                f"(papers={m_papers}, claims={m_claims}, nodes={m_nodes})"
            )
        for tbl, expected_cnt in (
            ("papers", int(m_papers)),
            ("claims", int(m_claims)),
            ("nodes", int(m_nodes)),
            ("cross_paper_edges", int(m_edges)),
        ):
            actual_cnt = int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
            if actual_cnt != expected_cnt:
                raise IncrementalUpdateError(
                    f"smoke validation failed: map meta count mismatch for {tbl} ({actual_cnt} != {expected_cnt})"
                )
        qc = conn.execute("PRAGMA quick_check").fetchone()
        if not qc or str(qc[0]).lower() != "ok":
            raise IncrementalUpdateError(f"smoke validation failed: map DB quick_check failed: {qc}")
    finally:
        conn.close()

    # 2. Reviews store validation.
    conn = sqlite3_mod.connect(f"{rev_db.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        missing = sorted(_REQUIRED_REVIEWS_TABLES - tables)
        if missing:
            raise IncrementalUpdateError(f"smoke validation failed: reviews DB missing tables {missing}")
        ver_row = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
        if not ver_row or str(ver_row[0]) != REVIEWS_SCHEMA_VERSION:
            raise IncrementalUpdateError(
                f"smoke validation failed: reviews schema_version mismatch ({ver_row!r} != {REVIEWS_SCHEMA_VERSION!r})"
            )
        entered_cnt = int(conn.execute("SELECT COUNT(*) FROM entered_papers").fetchone()[0])
        if entered_cnt <= 0:
            raise IncrementalUpdateError("smoke validation failed: reviews DB has zero entered_papers")
        reviews_cnt = int(conn.execute("SELECT COUNT(*) FROM paper_reviews").fetchone()[0])
        verif_cnt = int(conn.execute("SELECT COUNT(*) FROM paper_verifications").fetchone()[0])
        qc = conn.execute("PRAGMA quick_check").fetchone()
        if not qc or str(qc[0]).lower() != "ok":
            raise IncrementalUpdateError(f"smoke validation failed: reviews DB quick_check failed: {qc}")
    finally:
        conn.close()

    # 3. Tiled layout store validation.
    _validate_real_dir(tiles_dir, "snapshot tiles directory")
    conn = sqlite3_mod.connect(f"{lay_db.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        missing = sorted(_REQUIRED_LAYOUT_TABLES - tables)
        if missing:
            raise IncrementalUpdateError(f"smoke validation failed: layout DB missing tables {missing}")
        pending_cnt = int(conn.execute("SELECT COUNT(*) FROM pending_tiles").fetchone()[0])
        if pending_cnt != 0:
            raise IncrementalUpdateError(f"smoke validation failed: layout DB has {pending_cnt} pending dirty tiles")
        meta = {str(r[0]): str(r[1]) for r in conn.execute("SELECT key, value FROM meta").fetchall()}
        l_nodes = int(meta.get("total_nodes", -1))
        l_edges = int(meta.get("total_edges", -1))
        l_tiles = int(meta.get("total_tiles", -1))
        if l_nodes <= 0 or l_tiles <= 0:
            raise IncrementalUpdateError(
                f"smoke validation failed: non-empty counts required in layout DB (nodes={l_nodes}, tiles={l_tiles})"
            )
        for tbl, expected_cnt in (("nodes", l_nodes), ("edges", l_edges), ("active_tiles", l_tiles)):
            actual_cnt = int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
            if actual_cnt != expected_cnt:
                raise IncrementalUpdateError(
                    f"smoke validation failed: layout meta count mismatch for {tbl} ({actual_cnt} != {expected_cnt})"
                )
        for z, x, y in conn.execute("SELECT z, x, y FROM active_tiles").fetchall():
            tpath = tiles_dir / str(z) / str(x) / f"{y}.json"
            _refuse_symlink(tpath, f"tile {z}/{x}/{y}.json")
            if not tpath.is_file() or tpath.stat().st_size <= 0:
                raise IncrementalUpdateError(f"smoke validation failed: missing or empty tile {z}/{x}/{y}.json")
        qc = conn.execute("PRAGMA quick_check").fetchone()
        if not qc or str(qc[0]).lower() != "ok":
            raise IncrementalUpdateError(f"smoke validation failed: layout DB quick_check failed: {qc}")
    finally:
        conn.close()

    # 4. Serving map/FTS/layout/shell/bundle_meta validation.
    serve_map_dir = stage_dir / "map"
    _validate_real_dir(serve_map_dir, "release map directory")
    serve_map_db = serve_map_dir / SERVE_MAP_DB_FILENAME
    serve_fts_db = serve_map_dir / SERVE_FTS_DB_FILENAME
    serve_layout_db = serve_map_dir / LAYOUT_DB_FILENAME
    _refuse_symlink(serve_map_db, f"map/{SERVE_MAP_DB_FILENAME}")
    if not serve_map_db.is_file() or serve_map_db.stat().st_size <= 0:
        raise IncrementalUpdateError(f"smoke validation failed: map/{SERVE_MAP_DB_FILENAME} missing or empty")
    serve_map_sha_path = Path(f"{serve_map_db}.sha256")
    serve_map_sha: str | None = None
    if compute_serve_sha256 or serve_map_sha_path.exists() or serve_map_sha_path.is_symlink():
        serve_map_sha = _verify_sha256_sidecar(serve_map_db)

    conn = sqlite3_mod.connect(f"{serve_map_db.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        missing = sorted(_REQUIRED_SERVE_TABLES - tables)
        if missing:
            raise IncrementalUpdateError(f"smoke validation failed: map/{SERVE_MAP_DB_FILENAME} missing tables {missing}")
        for tbl in tables:
            esc = tbl.replace('"', '""')
            cols = {str(r[1]).lower() for r in conn.execute(f'PRAGMA table_info("{esc}")').fetchall()}
            if "quote" in cols:
                raise IncrementalUpdateError(
                    f"smoke validation failed: map/{SERVE_MAP_DB_FILENAME} table {tbl!r} contains forbidden quote column"
                )
            if tbl == "claims" and "evidence_summary" in cols:
                non_empty = conn.execute(
                    "SELECT 1 FROM claims WHERE evidence_summary IS NOT NULL AND TRIM(evidence_summary) != '' LIMIT 1"
                ).fetchone()
                if non_empty is not None:
                    raise IncrementalUpdateError(
                        f"smoke validation failed: map/{SERVE_MAP_DB_FILENAME} claims.evidence_summary must be empty"
                    )
        smeta_rows = conn.execute("SELECT build_commit, paper_count, claim_count FROM meta").fetchall()
        if len(smeta_rows) != 1:
            raise IncrementalUpdateError(
                f"smoke validation failed: expected 1 meta row in map/{SERVE_MAP_DB_FILENAME}, got {len(smeta_rows)}"
            )
        s_commit = str(smeta_rows[0][0] or "").strip().lower()
        if not _COMMIT_PREFIX_RE.fullmatch(s_commit) or not head_commit.startswith(s_commit):
            raise IncrementalUpdateError(
                f"smoke validation failed: map/{SERVE_MAP_DB_FILENAME} build_commit {s_commit!r} does not match {head_commit!r}"
            )
        s_papers = int(smeta_rows[0][1])
        s_claims = int(smeta_rows[0][2])
    finally:
        conn.close()

    _refuse_symlink(serve_fts_db, f"map/{SERVE_FTS_DB_FILENAME}")
    if not serve_fts_db.is_file() or serve_fts_db.stat().st_size <= 0:
        raise IncrementalUpdateError(f"smoke validation failed: map/{SERVE_FTS_DB_FILENAME} missing or empty")
    fconn = sqlite3_mod.connect(f"{serve_fts_db.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        fts_meta_rows = fconn.execute("SELECT schema_version, build_commit FROM fts_meta").fetchall()
        if len(fts_meta_rows) != 1 or str(fts_meta_rows[0][0]) != "1":
            raise IncrementalUpdateError(f"smoke validation failed: malformed fts_meta in map/{SERVE_FTS_DB_FILENAME}")
        fconn.execute("SELECT doc_id FROM search_docs LIMIT 1").fetchone()
        fconn.execute("SELECT rowid FROM search_fts WHERE search_fts MATCH '\"a4b_smoke_probe\"' LIMIT 1").fetchall()
    except sqlite3_mod.Error as exc:
        raise IncrementalUpdateError(f"smoke validation failed: map/{SERVE_FTS_DB_FILENAME} query error: {exc}") from exc
    finally:
        fconn.close()

    _refuse_symlink(serve_layout_db, f"map/{LAYOUT_DB_FILENAME}")
    if not serve_layout_db.is_file() or serve_layout_db.stat().st_size <= 0:
        raise IncrementalUpdateError(f"smoke validation failed: map/{LAYOUT_DB_FILENAME} missing or empty")

    site_dir = stage_dir / "site"
    _validate_real_dir(site_dir, "release site directory")
    for rel_site in ("index.html", "join.txt"):
        sp = site_dir / rel_site
        _refuse_symlink(sp, f"site/{rel_site}")
        if not sp.is_file() or sp.stat().st_size <= 0:
            raise IncrementalUpdateError(f"smoke validation failed: site/{rel_site} missing or empty")

    bundle_meta_path = stage_dir / "meta" / "bundle_meta.json"
    _refuse_symlink(bundle_meta_path, "meta/bundle_meta.json")
    if not bundle_meta_path.is_file() or bundle_meta_path.stat().st_size <= 0:
        raise IncrementalUpdateError("smoke validation failed: meta/bundle_meta.json missing or empty")
    bmeta = _loads_strict_json(bundle_meta_path.read_text(encoding="utf-8"), str(bundle_meta_path))
    if not isinstance(bmeta, dict) or bmeta.get("build_commit") != head_commit:
        raise IncrementalUpdateError("smoke validation failed: meta/bundle_meta.json build_commit mismatch")

    sha256_out = {
        MAP_DB_FILENAME: map_sha,
        REVIEWS_DB_FILENAME: rev_sha,
        LAYOUT_DB_FILENAME: lay_sha,
    }
    if serve_map_sha is not None:
        sha256_out[f"map/{SERVE_MAP_DB_FILENAME}"] = serve_map_sha

    return {
        "build_commit": head_commit,
        "generation": generation,
        "sha256": sha256_out,
        "counts": {
            "papers": int(m_papers),
            "claims": int(m_claims),
            "nodes": int(m_nodes),
            "edges": int(m_edges),
            "serve_papers": s_papers,
            "serve_claims": s_claims,
            "entered_papers": entered_cnt,
            "paper_reviews": reviews_cnt,
            "paper_verifications": verif_cnt,
            "layout_nodes": l_nodes,
            "layout_edges": l_edges,
            "layout_tiles": l_tiles,
        },
    }


def _load_state(state_path: Path) -> dict[str, Any] | None:
    _refuse_symlink(state_path, STATE_FILENAME)
    if not state_path.exists():
        return None
    if not state_path.is_file():
        raise IncrementalUpdateError(f"state file must be a regular file: {state_path}")
    doc = _loads_strict_json(state_path.read_text(encoding="utf-8"), str(state_path))
    if not isinstance(doc, dict):
        raise IncrementalUpdateError(f"{state_path}: expected JSON object")
    if doc.get("schema_version") != STATE_SCHEMA_VERSION:
        raise IncrementalUpdateError(f"{state_path}: unsupported schema_version {doc.get('schema_version')!r}")
    gen = doc.get("generation", 0)
    if isinstance(gen, bool) or not isinstance(gen, int) or gen < 0:
        raise IncrementalUpdateError(f"{state_path}: invalid generation {gen!r}")
    last_commit = str(doc.get("last_applied_commit") or "").strip().lower()
    if last_commit and not _COMMIT_40_RE.fullmatch(last_commit):
        raise IncrementalUpdateError(f"{state_path}: invalid last_applied_commit {last_commit!r}")
    active_slot = doc.get("active_slot")
    if active_slot is not None and active_slot not in VALID_SERVE_SLOTS:
        raise IncrementalUpdateError(f"{state_path}: invalid active_slot {active_slot!r}")
    return doc


def _save_state(
    state_path: Path,
    *,
    last_applied_commit: str,
    generation: int,
    needs_bootstrap: bool = False,
    active_slot: str | None = None,
) -> None:
    if active_slot is not None and active_slot not in VALID_SERVE_SLOTS:
        raise IncrementalUpdateError(f"invalid active_slot: {active_slot!r}")
    payload: dict[str, Any] = {
        "schema_version": STATE_SCHEMA_VERSION,
        "last_applied_commit": last_applied_commit,
        "generation": generation,
        "needs_bootstrap": needs_bootstrap,
        "updated_at": _utc_now_iso(),
        "stores": {
            "map_db": MAP_DB_FILENAME,
            "reviews_db": REVIEWS_DB_FILENAME,
            "layout_db": LAYOUT_DB_FILENAME,
            "tiles_dir": TILES_DIRNAME,
            "serve_slots_dir": SERVE_SLOTS_DIRNAME,
        },
    }
    if active_slot is not None:
        payload["active_slot"] = active_slot
    _atomic_write_text(state_path, json.dumps(payload, indent=2, sort_keys=True) + "\n", mode=0o644)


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
        raise IncrementalUpdateError("server restart command timed out after 60s") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise IncrementalUpdateError(f"server restart command failed: {detail[:400]}")


def _prune_old_releases(releases_dir: Path, *, active_target: Path, keep: int) -> list[str]:
    rel_res = releases_dir.resolve()
    active_res = active_target.resolve()
    candidates = [
        entry
        for entry in releases_dir.iterdir()
        if not entry.name.startswith(".") and entry.is_dir() and not entry.is_symlink()
    ]
    candidates.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
    kept = candidates[:keep]
    protected = {active_res, *(p.resolve() for p in kept)}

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


def _cleanup_stale_staging_dirs(releases_dir: Path) -> None:
    if not releases_dir.is_dir():
        return
    for entry in releases_dir.glob(".staging-*"):
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)


def _import_a4b_modules() -> dict[str, Any]:
    from a4b._sqlite import sqlite3 as sqlite3_mod
    from a4b.claims_hash import ClaimsHashError, claims_content_sha256
    from a4b.incremental_map_store import IncrementalMapStore
    from a4b.incremental_reviews_store import (
        IncrementalReviewsStore,
        QuestDefinition,
        ReviewRecord,
        VerificationRecord,
        make_reviewer_key,
    )
    from a4b.quests import load_quests
    from a4b.schema_v02 import safe_yaml_load
    from a4b.tiled_map_layout import LayoutEdge, LayoutNode, TiledMapLayoutStore

    return {
        "sqlite3": sqlite3_mod,
        "ClaimsHashError": ClaimsHashError,
        "claims_content_sha256": claims_content_sha256,
        "IncrementalMapStore": IncrementalMapStore,
        "IncrementalReviewsStore": IncrementalReviewsStore,
        "QuestDefinition": QuestDefinition,
        "ReviewRecord": ReviewRecord,
        "VerificationRecord": VerificationRecord,
        "make_reviewer_key": make_reviewer_key,
        "load_quests": load_quests,
        "safe_yaml_load": safe_yaml_load,
        "LayoutEdge": LayoutEdge,
        "LayoutNode": LayoutNode,
        "TiledMapLayoutStore": TiledMapLayoutStore,
    }


def _invoke_full_fallback(
    repo_root: Path,
    deploy_root: Path,
    releases_dir: Path,
    state_path: Path,
    *,
    generation: int,
    python_bin: str | Path | None,
    site_url: str,
    github_repo: str,
    keep_releases: int,
    step_timeout: int,
    restart_cmd: list[str] | None,
    no_restart: bool,
    force_full: bool,
    registry_index: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    server_dir = str(Path(__file__).resolve().parent)
    if server_dir not in sys.path:
        sys.path.insert(0, server_dir)
    import build_local_site

    rc, res = build_local_site._build_local_site_locked(
        repo_root,
        deploy_root,
        releases_dir,
        python_bin=python_bin,
        site_url=site_url,
        github_repo=github_repo,
        cache_dir=None,
        registry_index=registry_index,
        in_progress_json=None,
        keep_releases=keep_releases,
        step_timeout=max(step_timeout, build_local_site.DEFAULT_STEP_TIMEOUT),
        fts_timeout=build_local_site.DEFAULT_FTS_TIMEOUT,
        skip_fts=False,
        smoke_port=None,
        smoke_timeout=build_local_site.DEFAULT_SMOKE_TIMEOUT,
        restart_cmd=restart_cmd,
        no_restart=no_restart,
        skip_venv_link=True,
        force=True,
    )
    if rc == 0:
        _save_state(state_path, last_applied_commit="", generation=generation, needs_bootstrap=True)
    return rc, {"fallback": "full_build", **res}


def _replace_state_tree(src_dir: Path, state_dir: Path) -> None:
    for name in (
        MAP_DB_FILENAME,
        REVIEWS_DB_FILENAME,
        LAYOUT_DB_FILENAME,
    ):
        src_db = src_dir / name
        dst_db = state_dir / name
        _refuse_db_symlinks(dst_db, f"state db {name}")
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(f"{dst_db}{suffix}")
            if sidecar.exists():
                sidecar.unlink()
        os.replace(src_db, dst_db)
        for suffix in ("-wal", "-shm", "-journal"):
            src_side = Path(f"{src_db}{suffix}")
            if src_side.exists():
                os.replace(src_side, Path(f"{dst_db}{suffix}"))

    src_tiles = src_dir / TILES_DIRNAME
    dst_tiles = state_dir / TILES_DIRNAME
    _refuse_symlink(dst_tiles, "state tiles directory")
    backup_tiles = state_dir / f".tiles.old.{os.getpid()}"
    if backup_tiles.exists():
        shutil.rmtree(backup_tiles)
    if dst_tiles.exists():
        os.replace(dst_tiles, backup_tiles)
    try:
        os.replace(src_tiles, dst_tiles)
    except BaseException:
        if backup_tiles.exists() and not dst_tiles.exists():
            os.replace(backup_tiles, dst_tiles)
        raise
    if backup_tiles.exists():
        shutil.rmtree(backup_tiles)


def _apply_delta_to_stores(
    mods: dict[str, Any],
    repo_root: Path,
    map_db: Path,
    reviews_db: Path,
    layout_db: Path,
    tiles_dir: Path,
    *,
    is_bootstrap: bool,
    changed_paper_dirs: list[tuple[str, str]],
    deleted_paper_ids: list[str],
    changed_review_paths: list[str],
    deleted_review_paths: list[str],
    changed_verif_paper_ids: list[str],
    deleted_verif_paper_ids: list[str],
    layout_max_zoom: int,
) -> dict[str, Any]:
    sqlite3_mod = mods["sqlite3"]
    safe_yaml_load = mods["safe_yaml_load"]
    schema_repo_root = repo_root if (repo_root / "schema").is_dir() else None

    # Parse and validate all inputs BEFORE mutating any store.
    papers_to_upsert: list[dict[str, Any]] = []
    paper_claims_cache: dict[str, tuple[set[str], bytes] | None] = {}
    for paper_id, rel_dir in changed_paper_dirs:
        doc, real_cids, claims_raw = _parse_paper_folder(repo_root / rel_dir, paper_id, safe_yaml_load)
        papers_to_upsert.append(doc)
        paper_claims_cache[paper_id] = (real_cids, claims_raw)

    parsed_reviews: list[tuple[str, str, list[Any]]] = []
    effective_review_paths = set(changed_review_paths)
    if not is_bootstrap:
        for _, rel_dir in changed_paper_dirs:
            rev_dir = repo_root / rel_dir / "reviews"
            if rev_dir.is_dir() and not rev_dir.is_symlink():
                for rf in sorted(rev_dir.glob("*.yaml")):
                    if not rf.is_symlink() and rf.is_file():
                        effective_review_paths.add(rf.relative_to(repo_root).as_posix())
    for rel_path in sorted(effective_review_paths):
        parsed_reviews.append(
            _parse_review_file(
                repo_root,
                rel_path,
                safe_yaml_load=safe_yaml_load,
                claims_content_sha256=mods["claims_content_sha256"],
                ClaimsHashError=mods["ClaimsHashError"],
                ReviewRecord=mods["ReviewRecord"],
                make_reviewer_key=mods["make_reviewer_key"],
                paper_claims_cache=paper_claims_cache,
            )
        )

    parsed_verifs: dict[str, list[Any]] = {}
    for paper_id in changed_verif_paper_ids:
        parsed_verifs[paper_id] = _parse_verification_file(repo_root, paper_id, mods["VerificationRecord"])

    quest_defs: list[Any] | None = None
    if is_bootstrap:
        quests_yaml = repo_root / "src" / "a4b" / "quests.yaml"
        if quests_yaml.is_file() and not quests_yaml.is_symlink():
            quest_defs = [
                mods["QuestDefinition"](
                    quest_id=q["slug"],
                    paper_ids=tuple(q["pmcids"]),
                    goal_count=q.get("goal_count"),
                    status=q.get("status", "active"),
                )
                for q in mods["load_quests"](quests_yaml)
            ]

    upsert_paper_ids = [p["paper_id"] for p in papers_to_upsert]
    affected_paper_ids = sorted(set(upsert_paper_ids) | set(deleted_paper_ids))

    old_bundles: set[str] = set()
    old_noforms: set[str] = set()
    old_nodes: set[str] = set()
    if not is_bootstrap and affected_paper_ids:
        old_bundles, old_noforms, old_nodes = _collect_existing_map_refs(sqlite3_mod, map_db, affected_paper_ids)

    # 1. IncrementalMapStore update.
    with mods["IncrementalMapStore"](map_db, repo_root=schema_repo_root) as map_store:
        map_res = map_store.apply_batch(
            papers_to_upsert=papers_to_upsert,
            paper_ids_to_delete=deleted_paper_ids,
        )

    new_bundles: set[str] = set()
    new_noforms: set[str] = set()
    new_nodes: set[str] = set()
    if not is_bootstrap and upsert_paper_ids:
        new_bundles, new_noforms, new_nodes = _collect_existing_map_refs(sqlite3_mod, map_db, upsert_paper_ids)

    # 2. IncrementalReviewsStore update.
    review_upserts: list[Any] = []
    review_upsert_keys: set[tuple[str, str, str]] = set()
    touched_review_pairs: set[tuple[str, str]] = set()
    for paper_id, rkey, recs in parsed_reviews:
        touched_review_pairs.add((paper_id, rkey))
        for rec in recs:
            review_upserts.append(rec)
            review_upsert_keys.add((rec.paper_id, rec.claim_id, rkey))

    review_deletes: set[tuple[str, str, str]] = set()
    filing_deletes: set[tuple[str, str]] = set()
    verif_upserts: list[Any] = []
    verif_upsert_keys: set[tuple[str, str]] = set()
    for paper_id, recs in parsed_verifs.items():
        for rec in recs:
            verif_upserts.append(rec)
            verif_upsert_keys.add((rec.paper_id, rec.claim_id))
    verif_deletes: set[tuple[str, str]] = set()

    if not is_bootstrap and reviews_db.is_file():
        conn = sqlite3_mod.connect(str(reviews_db))
        try:
            for paper_id in deleted_paper_ids:
                for cid, rk in conn.execute(
                    "SELECT claim_id, reviewer_key FROM paper_reviews WHERE paper_id = ?",
                    (paper_id,),
                ).fetchall():
                    key = (paper_id, str(cid), str(rk))
                    if key not in review_upsert_keys:
                        review_deletes.add(key)
                for (rk,) in conn.execute(
                    "SELECT reviewer_key FROM review_filings WHERE paper_id = ?",
                    (paper_id,),
                ).fetchall():
                    filing_deletes.add((paper_id, str(rk)))
                for (cid,) in conn.execute(
                    "SELECT claim_id FROM paper_verifications WHERE paper_id = ?",
                    (paper_id,),
                ).fetchall():
                    vkey = (paper_id, str(cid))
                    if vkey not in verif_upsert_keys:
                        verif_deletes.add(vkey)

            for paper_id, rkey in touched_review_pairs:
                for (cid,) in conn.execute(
                    "SELECT claim_id FROM paper_reviews WHERE paper_id = ? AND reviewer_key = ?",
                    (paper_id, rkey),
                ).fetchall():
                    key = (paper_id, str(cid), rkey)
                    if key not in review_upsert_keys:
                        review_deletes.add(key)

            for rel_path in deleted_review_paths:
                target = _deleted_review_target(rel_path)
                if target is None:
                    continue
                paper_id, login_lower = target
                for cid, rk in conn.execute(
                    "SELECT claim_id, reviewer_key FROM paper_reviews WHERE paper_id = ? AND LOWER(reviewer) = ?",
                    (paper_id, login_lower),
                ).fetchall():
                    key = (paper_id, str(cid), str(rk))
                    if key not in review_upsert_keys:
                        review_deletes.add(key)
                for (rk,) in conn.execute(
                    "SELECT reviewer_key FROM review_filings WHERE paper_id = ? AND LOWER(reviewer) = ?",
                    (paper_id, login_lower),
                ).fetchall():
                    filing_deletes.add((paper_id, str(rk)))

            verif_clear_ids = sorted(set(changed_verif_paper_ids) | set(deleted_verif_paper_ids))
            for paper_id in verif_clear_ids:
                for (cid,) in conn.execute(
                    "SELECT claim_id FROM paper_verifications WHERE paper_id = ?",
                    (paper_id,),
                ).fetchall():
                    vkey = (paper_id, str(cid))
                    if vkey not in verif_upsert_keys:
                        verif_deletes.add(vkey)
        finally:
            conn.close()

    # Keep filing_deletes disjoint from any reviewer with surviving upserts in this batch.
    active_review_pairs = {(r.paper_id, mods["make_reviewer_key"](r.reviewer, r.reviewer_id)) for r in review_upserts}
    filing_deletes = {fk for fk in filing_deletes if fk not in active_review_pairs}

    with mods["IncrementalReviewsStore"](reviews_db) as rev_store:
        rev_res = rev_store.apply_batch(
            review_upserts=review_upserts,
            review_deletes=sorted(review_deletes),
            verification_upserts=verif_upserts,
            verification_deletes=sorted(verif_deletes),
            quest_defs=quest_defs,
            review_filing_deletes=sorted(filing_deletes),
            entered_papers=upsert_paper_ids,
            removed_papers=deleted_paper_ids,
        )

    # 3. TiledMapLayoutStore update (only touched nodes/edges on incremental runs).
    with mods["TiledMapLayoutStore"](layout_db, tiles_dir, max_zoom=layout_max_zoom) as layout_store:
        _sync_layout_from_map(
            sqlite3_mod,
            map_db,
            layout_store,
            mods["LayoutNode"],
            mods["LayoutEdge"],
            full_sync=is_bootstrap,
            touched_bundle_ids=old_bundles | new_bundles,
            touched_noform_keys=old_noforms | new_noforms,
            touched_node_ids=old_nodes | new_nodes,
        )
        layout_stats = layout_store.stats()

    return {
        "map": {
            "papers_upserted": map_res.papers_upserted,
            "papers_deleted": map_res.papers_deleted,
            "total_papers": map_res.total_papers,
            "total_claims": map_res.total_claims,
            "total_nodes": map_res.total_nodes,
            "total_edges": map_res.total_edges,
            "elapsed_ms": round(map_res.elapsed_ms, 2),
        },
        "reviews": {
            "reviews_upserted": rev_res.reviews_upserted,
            "reviews_deleted": rev_res.reviews_deleted,
            "verifications_upserted": rev_res.verifications_upserted,
            "verifications_deleted": rev_res.verifications_deleted,
            "elapsed_ms": round(rev_res.elapsed_ms, 2),
        },
        "layout": dict(layout_stats),
    }


def _incremental_update_locked(
    repo_root: Path,
    deploy_root: Path,
    releases_dir: Path,
    state_dir: Path,
    *,
    bootstrap: bool,
    force_full: bool,
    allow_full_fallback: bool,
    allow_non_data_advance: bool = False,
    python_bin: str | Path | None,
    registry_index: Path | None,
    skip_venv_link: bool,
    no_smoke_test: bool,
    smoke_port: int | None,
    smoke_timeout: int,
    views_dir: Path | None,
    serve_python: str | Path | None,
    site_url: str,
    github_repo: str,
    keep_releases: int,
    step_timeout: int,
    restart_cmd: list[str] | None,
    no_restart: bool,
    layout_max_zoom: int,
    compute_serve_sha256: bool = False,
) -> tuple[int, dict[str, Any]]:
    t_start = time.perf_counter()
    current_link = deploy_root / "current"
    if (current_link.exists() or current_link.is_symlink()) and not current_link.is_symlink():
        raise IncrementalUpdateError(f"refusing to replace non-symlink {current_link}")

    state_path = state_dir / STATE_FILENAME
    map_db = state_dir / MAP_DB_FILENAME
    reviews_db = state_dir / REVIEWS_DB_FILENAME
    layout_db = state_dir / LAYOUT_DB_FILENAME
    tiles_dir = state_dir / TILES_DIRNAME

    for db_p, lbl in (
        (map_db, MAP_DB_FILENAME),
        (reviews_db, REVIEWS_DB_FILENAME),
        (layout_db, LAYOUT_DB_FILENAME),
    ):
        _refuse_db_symlinks(db_p, lbl)
    _refuse_symlink(tiles_dir, TILES_DIRNAME)

    head_sha = _git_head_commit(repo_root, timeout=min(step_timeout, 60))
    prior_commit, prior_deployed_at = _read_prior_status(deploy_root)
    state = _load_state(state_path)
    last_commit = str(state.get("last_applied_commit") or "").strip().lower() if state else ""
    prev_gen = int(state.get("generation", 0)) if state else 0
    needs_bootstrap = bool(state.get("needs_bootstrap", False)) if state else True
    active_slot = state.get("active_slot") if state else None
    active_slot_dir = _slot_dir(state_dir, active_slot) if active_slot is not None else None
    inactive_slot = _other_slot(active_slot)
    inactive_slot_dir = _slot_dir(state_dir, inactive_slot)

    def _record_failure(result_code: str, msg: str) -> None:
        status_path = deploy_root / "status.json"
        if status_path.is_symlink():
            return
        _write_status(
            deploy_root,
            last_deploy_result=result_code,
            detail=msg,
            build_commit=prior_commit or last_commit,
            deployed_at=prior_deployed_at,
            generation=prev_gen if prev_gen > 0 else None,
        )

    if force_full:
        if allow_full_fallback:
            return _invoke_full_fallback(
                repo_root,
                deploy_root,
                releases_dir,
                state_path,
                generation=prev_gen,
                python_bin=python_bin,
                site_url=site_url,
                github_repo=github_repo,
                keep_releases=keep_releases,
                step_timeout=step_timeout,
                restart_cmd=restart_cmd,
                no_restart=no_restart,
                force_full=True,
                registry_index=registry_index,
            )
        msg = "full build requested via --force-full without --allow-full-fallback"
        _record_failure("fallback_full_build_required", msg)
        return 2, {
            "status": "fallback_full_build_required",
            "build_commit": head_sha,
            "reason": msg,
        }

    active_slot_ready = (
        active_slot_dir is not None
        and (active_slot_dir / SERVE_MAP_DB_FILENAME).is_file()
        and (active_slot_dir / SERVE_FTS_DB_FILENAME).is_file()
    )
    all_state_present = (
        state is not None
        and bool(last_commit)
        and not needs_bootstrap
        and map_db.is_file()
        and reviews_db.is_file()
        and layout_db.is_file()
        and tiles_dir.is_dir()
        and active_slot_ready
    )
    active_release = _current_release_dir(deploy_root, releases_dir)
    if (
        not bootstrap
        and all_state_present
        and head_sha == last_commit
        and active_release is not None
        and (active_release / MAP_DB_FILENAME).is_file()
        and (active_release / REVIEWS_DB_FILENAME).is_file()
        and (active_release / LAYOUT_DB_FILENAME).is_file()
        and (active_release / "map" / SERVE_MAP_DB_FILENAME).is_file()
        and (active_release / "map" / SERVE_FTS_DB_FILENAME).is_file()
        and (active_release / "map" / LAYOUT_DB_FILENAME).is_file()
        and (active_release / "site" / "index.html").is_file()
        and (active_release / "meta" / "bundle_meta.json").is_file()
    ):
        return 0, {
            "status": "noop",
            "build_commit": head_sha,
            "generation": prev_gen,
            "deploy_root": str(deploy_root),
            "release_dir": str(active_release),
        }

    is_bootstrap = bootstrap or not all_state_present
    if is_bootstrap:
        paper_dirs, review_paths, verif_ids = _discover_full_corpus(repo_root)
        deleted_papers: list[str] = []
        deleted_reviews: list[str] = []
        deleted_verifs: list[str] = []
        delta_summary = {
            "mode": "bootstrap",
            "papers_changed": len(paper_dirs),
            "papers_deleted": 0,
            "reviews_changed": len(review_paths),
            "reviews_deleted": 0,
            "verifications_changed": len(verif_ids),
            "verifications_deleted": 0,
        }
    else:
        if not _git_is_ancestor(repo_root, last_commit, head_sha, timeout=min(step_timeout, 60)):
            msg = f"last_applied_commit {last_commit[:12]} is not an ancestor of HEAD {head_sha[:12]}"
            if allow_full_fallback:
                return _invoke_full_fallback(
                    repo_root,
                    deploy_root,
                    releases_dir,
                    state_path,
                    generation=prev_gen,
                    python_bin=python_bin,
                    site_url=site_url,
                    github_repo=github_repo,
                    keep_releases=keep_releases,
                    step_timeout=step_timeout,
                    restart_cmd=restart_cmd,
                    no_restart=no_restart,
                    force_full=False,
                    registry_index=registry_index,
                )
            _record_failure("fallback_full_build_required", msg)
            return 2, {
                "status": "fallback_full_build_required",
                "build_commit": head_sha,
                "last_applied_commit": last_commit,
                "reason": msg,
            }

        raw_delta = _git_diff_name_status(repo_root, last_commit, head_sha, timeout=min(step_timeout, 60))
        classified = classify_git_delta(repo_root, raw_delta)
        non_data_meta: dict[str, Any] = {}
        if not classified.data_only:
            sample = ", ".join(classified.non_data_paths[:5])
            msg = f"non-data paths changed ({len(classified.non_data_paths)}): {sample}"
            if allow_full_fallback:
                return _invoke_full_fallback(
                    repo_root,
                    deploy_root,
                    releases_dir,
                    state_path,
                    generation=prev_gen,
                    python_bin=python_bin,
                    site_url=site_url,
                    github_repo=github_repo,
                    keep_releases=keep_releases,
                    step_timeout=step_timeout,
                    restart_cmd=restart_cmd,
                    no_restart=no_restart,
                    force_full=False,
                    registry_index=registry_index,
                )
            if allow_non_data_advance:
                non_data_meta = {
                    "non_data_paths_count": len(classified.non_data_paths),
                    "non_data_paths_sample": list(classified.non_data_paths[:5]),
                }
            else:
                _record_failure("fallback_full_build_required", msg)
                return 2, {
                    "status": "fallback_full_build_required",
                    "build_commit": head_sha,
                    "last_applied_commit": last_commit,
                    "non_data_paths": list(classified.non_data_paths),
                    "reason": msg,
                }

        paper_dirs = list(classified.changed_paper_dirs)
        deleted_papers = list(classified.deleted_paper_ids)
        review_paths = list(classified.changed_review_paths)
        deleted_reviews = list(classified.deleted_review_paths)
        verif_ids = list(classified.changed_verif_paper_ids)
        deleted_verifs = list(classified.deleted_verif_paper_ids)
        delta_summary = {
            "mode": "incremental",
            "base_commit": last_commit,
            "papers_changed": len(paper_dirs),
            "papers_deleted": len(deleted_papers),
            "reviews_changed": len(review_paths),
            "reviews_deleted": len(deleted_reviews),
            "verifications_changed": len(verif_ids),
            "verifications_deleted": len(deleted_verifs),
            **non_data_meta,
        }

    mods = _import_a4b_modules()
    sqlite3_mod = mods["sqlite3"]
    new_gen = prev_gen + 1
    short_sha = head_sha[:12]
    stage_dir: Path | None = None
    bootstrap_tmp_dir: Path | None = None
    activated = False

    script_root = _script_repo_root()
    code_repo_root = repo_root if (repo_root / "src" / "a4b" / "incremental_serve_db.py").is_file() else script_root
    data_repo_root = (
        repo_root
        if (repo_root / "scripts" / "check_path_leaks.py").is_file() and (repo_root / "registry").is_dir()
        else code_repo_root
    )
    serve_py = _resolve_serve_python(serve_python, active_release)
    reusable_venv = None if skip_venv_link else _resolve_reusable_venv(active_release, serve_py)

    current_phase = "init"
    phase_started = t_start

    def _enter_phase(name: str) -> None:
        nonlocal current_phase, phase_started
        current_phase = name
        phase_started = time.perf_counter()

    try:
        _cleanup_stale_staging_dirs(releases_dir)

        if is_bootstrap:
            bootstrap_tmp_dir = Path(tempfile.mkdtemp(prefix=f".bootstrap-{short_sha}-", dir=state_dir))
            work_map_db = bootstrap_tmp_dir / MAP_DB_FILENAME
            work_reviews_db = bootstrap_tmp_dir / REVIEWS_DB_FILENAME
            work_layout_db = bootstrap_tmp_dir / LAYOUT_DB_FILENAME
            work_tiles_dir = bootstrap_tmp_dir / TILES_DIRNAME
        else:
            work_map_db = map_db
            work_reviews_db = reviews_db
            work_layout_db = layout_db
            work_tiles_dir = tiles_dir

        _assert_inactive_slot_safe(deploy_root, inactive_slot_dir, inactive_slot)
        work_serve_map_db = inactive_slot_dir / SERVE_MAP_DB_FILENAME
        work_serve_fts_db = inactive_slot_dir / SERVE_FTS_DB_FILENAME

        _enter_phase("stores_bootstrap" if is_bootstrap else "stores_delta")
        with _temp_cwd(data_repo_root):
            store_summary = _apply_delta_to_stores(
                mods,
                repo_root,
                work_map_db,
                work_reviews_db,
                work_layout_db,
                work_tiles_dir,
                is_bootstrap=is_bootstrap,
                changed_paper_dirs=paper_dirs,
                deleted_paper_ids=deleted_papers,
                changed_review_paths=review_paths,
                deleted_review_paths=deleted_reviews,
                changed_verif_paper_ids=verif_ids,
                deleted_verif_paper_ids=deleted_verifs,
                layout_max_zoom=layout_max_zoom,
            )

        stage_dir = Path(tempfile.mkdtemp(prefix=f".staging-{short_sha}-{new_gen}-", dir=releases_dir))
        os.chmod(stage_dir, 0o755)
        stage_map_dir = stage_dir / "map"
        stage_map_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(stage_map_dir, 0o755)

        _enter_phase("snapshot_stores")
        _snapshot_sqlite(sqlite3_mod, work_map_db, stage_dir / MAP_DB_FILENAME)
        _snapshot_sqlite(sqlite3_mod, work_reviews_db, stage_dir / REVIEWS_DB_FILENAME)
        _snapshot_sqlite(sqlite3_mod, work_layout_db, stage_dir / LAYOUT_DB_FILENAME)
        tiles_copied = _snapshot_tiles(work_tiles_dir, stage_dir / TILES_DIRNAME)

        deployed_at = _utc_now_iso()
        serve_src_map: Path | None = None
        serve_src_fts: Path | None = None
        serve_seed_commit = ""
        serve_apply_delta = False
        serve_upsert_dirs: list[Path] = []
        serve_delete_ids: list[str] = []
        slot_map_exists = work_serve_map_db.exists()
        if slot_map_exists:
            slot_info = _probe_serve_db(sqlite3_mod, work_serve_map_db, work_serve_fts_db)
            if slot_info is None:
                raise IncrementalUpdateError(
                    f"inactive serve slot {inactive_slot} has invalid database: {work_serve_map_db}"
                )
            _, _, slot_commit = slot_info
            slot_full_sha = _git_resolve_commit(repo_root, slot_commit, timeout=min(step_timeout, 60))
            if slot_full_sha == head_sha:
                serve_op = "reuse"
                serve_mode = "slot_reuse"
            else:
                if not _git_is_ancestor(repo_root, slot_full_sha, head_sha, timeout=min(step_timeout, 60)):
                    raise IncrementalUpdateError(
                        f"inactive slot {inactive_slot} commit {slot_full_sha[:12]} is not an ancestor of HEAD {head_sha[:12]}"
                    )
                slot_raw = _git_diff_name_status(repo_root, slot_full_sha, head_sha, timeout=min(step_timeout, 60))
                slot_cls = classify_git_delta(repo_root, slot_raw)
                serve_op = "incremental"
                serve_mode = "incremental"
                serve_upsert_dirs = [repo_root / rel for _, rel in slot_cls.changed_paper_dirs]
                serve_delete_ids = list(slot_cls.deleted_paper_ids)
        else:
            seed_info = None
            if active_slot_dir is not None and (active_slot_dir / SERVE_MAP_DB_FILENAME).is_file():
                seed_info = _probe_serve_db(
                    sqlite3_mod,
                    active_slot_dir / SERVE_MAP_DB_FILENAME,
                    active_slot_dir / SERVE_FTS_DB_FILENAME,
                )
            if seed_info is None:
                seed_info = _probe_seed_source(sqlite3_mod, active_release)
            if seed_info is not None:
                serve_src_map, serve_src_fts, serve_seed_commit = seed_info
                seed_full_sha = _git_resolve_commit(repo_root, serve_seed_commit, timeout=min(step_timeout, 60))
                serve_op = "seed"
                if seed_full_sha != head_sha:
                    if not _git_is_ancestor(repo_root, seed_full_sha, head_sha, timeout=min(step_timeout, 60)):
                        raise IncrementalUpdateError(
                            f"seed commit {seed_full_sha[:12]} is not an ancestor of HEAD {head_sha[:12]}"
                        )
                    seed_raw = _git_diff_name_status(repo_root, seed_full_sha, head_sha, timeout=min(step_timeout, 60))
                    seed_cls = classify_git_delta(repo_root, seed_raw)
                    serve_upsert_dirs = [repo_root / rel for _, rel in seed_cls.changed_paper_dirs]
                    serve_delete_ids = list(seed_cls.deleted_paper_ids)
                    serve_apply_delta = True
                    serve_mode = "seed_plus_delta"
                else:
                    serve_mode = "seed"
            else:
                serve_op = "bootstrap_streaming"
                serve_mode = "bootstrap_streaming"

        _enter_phase(f"serve_db:{serve_mode}")
        inactive_slot_dir.mkdir(parents=True, exist_ok=True)
        serve_summary = _run_serve_db_update(
            serve_py=serve_py,
            python_bin=python_bin,
            code_repo_root=code_repo_root,
            data_repo_root=data_repo_root,
            repo_root=repo_root,
            work_serve_map_db=work_serve_map_db,
            work_serve_fts_db=work_serve_fts_db,
            stage_map_dir=stage_map_dir,
            op=serve_op,
            build_commit=head_sha,
            built_at=deployed_at,
            upsert_dirs=serve_upsert_dirs,
            delete_ids=serve_delete_ids,
            registry_index=registry_index,
            views_dir=views_dir,
            timeout=step_timeout,
            src_map_db=serve_src_map,
            src_fts_db=serve_src_fts,
            seed_commit=serve_seed_commit,
            apply_delta=serve_apply_delta,
            compute_serve_sha256=compute_serve_sha256,
        )
        store_summary["serve"] = {"mode": serve_mode, "slot": inactive_slot, **serve_summary}

        _link_or_copy_file(stage_dir / LAYOUT_DB_FILENAME, stage_map_dir / LAYOUT_DB_FILENAME)
        _link_or_copy_file(
            stage_dir / f"{LAYOUT_DB_FILENAME}.sha256",
            stage_map_dir / f"{LAYOUT_DB_FILENAME}.sha256",
        )

        _enter_phase("thin_shell")
        _run_build_thin_shell(
            serve_py=serve_py,
            python_bin=python_bin,
            code_repo_root=code_repo_root,
            repo_root=repo_root,
            map_db_path=stage_map_dir / SERVE_MAP_DB_FILENAME,
            reviews_db_path=stage_dir / REVIEWS_DB_FILENAME,
            out_site_dir=stage_dir / "site",
            site_url=site_url,
            github_repo=github_repo,
            registry_index=registry_index,
            timeout=step_timeout,
        )

        stage_meta_dir = stage_dir / "meta"
        stage_meta_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(stage_meta_dir, 0o755)
        bundle_meta = {
            "build_commit": head_sha,
            "built_at": deployed_at,
            "generation": new_gen,
            "schema_version": RELEASE_SCHEMA_VERSION,
            "mode": delta_summary["mode"],
        }
        _atomic_write_text(
            stage_meta_dir / "bundle_meta.json",
            json.dumps(bundle_meta, indent=2, sort_keys=True) + "\n",
            mode=0o644,
        )

        _enter_phase("validate_stage")
        val_info = _validate_stage_release(
            sqlite3_mod,
            stage_dir,
            head_commit=head_sha,
            generation=new_gen,
            compute_serve_sha256=compute_serve_sha256,
        )

        smoke_python: Path | None = None
        if reusable_venv is not None:
            smoke_python = _link_venv(stage_dir, reusable_venv)
        elif serve_py is not None:
            smoke_python = serve_py

        if not no_smoke_test and smoke_python is not None:
            target_port = smoke_port if smoke_port is not None else _pick_ephemeral_port()
            smoke_env = _subprocess_env(
                code_repo_root=code_repo_root,
                registry_index=registry_index,
                include_pythonpath=not (stage_dir / "venv").is_symlink(),
            )
            _enter_phase("smoke_check")
            _smoke_check_server(
                stage_dir,
                head_sha,
                venv_python=smoke_python,
                smoke_port=target_port,
                timeout=smoke_timeout,
                env=smoke_env,
            )

        final_dir = _unique_release_dir(releases_dir, f"{short_sha}-{new_gen}")
        release_meta = {
            "schema_version": RELEASE_SCHEMA_VERSION,
            "source": "incremental",
            "build_commit": head_sha,
            "generation": new_gen,
            "built_at": deployed_at,
            "release_dir": final_dir.name,
            "sha256": val_info["sha256"],
            "counts": val_info["counts"],
            "tiles_snapshotted": tiles_copied,
            "delta": delta_summary,
            "serve_mode": serve_mode,
            "active_slot": inactive_slot,
        }
        _atomic_write_text(
            stage_dir / "release_meta.json",
            json.dumps(release_meta, indent=2, sort_keys=True) + "\n",
            mode=0o644,
        )

        if is_bootstrap and bootstrap_tmp_dir is not None:
            _replace_state_tree(bootstrap_tmp_dir, state_dir)
            shutil.rmtree(bootstrap_tmp_dir, ignore_errors=True)
            bootstrap_tmp_dir = None

        prev_link_target = os.readlink(current_link) if current_link.is_symlink() else None
        prev_resolved = current_link.resolve() if current_link.is_symlink() and current_link.exists() else None
        effective_restart_cmd = restart_cmd if restart_cmd is not None else list(DEFAULT_RESTART_CMD)

        _enter_phase("activate")
        activated = True
        restarted = False
        os.replace(stage_dir, final_dir)
        stage_dir = None
        try:
            _switch_current_symlink(deploy_root, current_link, f"releases/{final_dir.name}")
            if not no_restart:
                _run_restart(effective_restart_cmd)
                restarted = True
            _save_state(
                state_path,
                last_applied_commit=head_sha,
                generation=new_gen,
                needs_bootstrap=False,
                active_slot=inactive_slot,
            )
            _write_status(
                deploy_root,
                last_deploy_result="deployed",
                detail=f"deployed {final_dir.name}",
                build_commit=head_sha,
                deployed_at=deployed_at,
                release_dir=final_dir.name,
                generation=new_gen,
                mode=delta_summary["mode"],
            )
        except BaseException as act_exc:
            in_main = threading.current_thread() is threading.main_thread()
            prev_rb_sigterm: Any = None
            if in_main:
                prev_rb_sigterm = signal.getsignal(signal.SIGTERM)
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            try:
                _switch_current_symlink(deploy_root, current_link, prev_link_target)
                safe_to_delete = not restarted
                if restarted and not no_restart and prev_link_target is not None:
                    _run_restart(effective_restart_cmd)
                    safe_to_delete = True
                if safe_to_delete and (prev_resolved is None or final_dir.resolve() != prev_resolved):
                    shutil.rmtree(final_dir, ignore_errors=True)
                _record_failure(
                    "failed",
                    f"rolled back {final_dir.name}: "
                    f"{_format_failure_detail(act_exc, phase='activate', phase_elapsed_s=time.perf_counter() - phase_started, total_elapsed_s=time.perf_counter() - t_start)}",
                )
                if isinstance(act_exc, (KeyboardInterrupt, SystemExit)):
                    raise act_exc
                raise IncrementalUpdateError(f"activation failed for {final_dir.name}: {act_exc}") from act_exc
            finally:
                if in_main and prev_rb_sigterm is not None:
                    signal.signal(signal.SIGTERM, prev_rb_sigterm)

        removed = _prune_old_releases(releases_dir, active_target=final_dir, keep=keep_releases)
        elapsed_ms = (time.perf_counter() - t_start) * 1000.0
        return 0, {
            "status": "deployed",
            "mode": delta_summary["mode"],
            "build_commit": head_sha,
            "generation": new_gen,
            "release_dir": str(final_dir),
            "active_slot": inactive_slot,
            "sha256": val_info["sha256"],
            "counts": val_info["counts"],
            "delta": delta_summary,
            "stores": store_summary,
            "pruned": removed,
            "elapsed_ms": round(elapsed_ms, 2),
        }
    except BaseException as exc:
        if not activated:
            _record_failure(
                "failed",
                _format_failure_detail(
                    exc,
                    phase=current_phase,
                    phase_elapsed_s=time.perf_counter() - phase_started,
                    total_elapsed_s=time.perf_counter() - t_start,
                ),
            )
        raise
    finally:
        if stage_dir is not None and stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        if bootstrap_tmp_dir is not None and bootstrap_tmp_dir.exists():
            shutil.rmtree(bootstrap_tmp_dir, ignore_errors=True)


def run_incremental_update(
    repo_root: str | Path,
    deploy_root: str | Path,
    *,
    state_dir: str | Path | None = None,
    bootstrap: bool = False,
    force_full: bool = False,
    allow_full_fallback: bool = False,
    allow_non_data_advance: bool = False,
    python_bin: str | Path | None = None,
    registry_index: str | Path | None = None,
    skip_venv_link: bool = False,
    no_smoke_test: bool = False,
    smoke_port: int | None = None,
    smoke_timeout: int = DEFAULT_SMOKE_TIMEOUT,
    views_dir: str | Path | None = None,
    serve_python: str | Path | None = None,
    site_url: str = DEFAULT_SITE_URL,
    github_repo: str = DEFAULT_GITHUB_REPO,
    keep_releases: int = DEFAULT_KEEP_RELEASES,
    step_timeout: int = DEFAULT_STEP_TIMEOUT,
    restart_cmd: list[str] | None = None,
    no_restart: bool = False,
    lock_file: str | Path | None = None,
    layout_max_zoom: int = 6,
    compute_serve_sha256: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Run an atomic incremental local release update under `<deploy-root>/.deploy.lock`."""
    if isinstance(keep_releases, bool) or keep_releases < 1:
        raise IncrementalUpdateError(f"invalid --keep-releases: {keep_releases!r}")
    if isinstance(step_timeout, bool) or step_timeout < 1:
        raise IncrementalUpdateError(f"invalid --step-timeout: {step_timeout!r}")
    if isinstance(smoke_timeout, bool) or smoke_timeout < 1:
        raise IncrementalUpdateError(f"invalid --smoke-timeout: {smoke_timeout!r}")
    if smoke_port is not None:
        _validate_port(smoke_port, "--smoke-port")

    rpath = _validate_real_dir(Path(repo_root), "repo root")
    dpath = _validate_real_dir(Path(deploy_root), "deploy root", must_exist=False)
    sdir_raw = Path(state_dir) if state_dir is not None else (dpath / DEFAULT_STATE_DIRNAME)
    sdir = _validate_real_dir(sdir_raw, "state directory", must_exist=False)
    reg_idx = _validate_registry_index(registry_index)
    vdir = _validate_real_dir(Path(views_dir), "views directory") if views_dir is not None else None

    dpath.mkdir(parents=True, exist_ok=True)
    releases_dir = _validate_real_dir(dpath / "releases", "releases directory", must_exist=False)
    releases_dir.mkdir(exist_ok=True)
    os.chmod(releases_dir, 0o755)
    sdir.mkdir(parents=True, exist_ok=True)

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
        return _incremental_update_locked(
            rpath,
            dpath,
            releases_dir,
            sdir,
            bootstrap=bootstrap,
            force_full=force_full,
            allow_full_fallback=allow_full_fallback,
            allow_non_data_advance=allow_non_data_advance,
            python_bin=python_bin,
            registry_index=reg_idx,
            skip_venv_link=skip_venv_link,
            no_smoke_test=no_smoke_test,
            smoke_port=smoke_port,
            smoke_timeout=smoke_timeout,
            views_dir=vdir,
            serve_python=serve_python,
            site_url=site_url,
            github_repo=github_repo,
            keep_releases=keep_releases,
            step_timeout=step_timeout,
            restart_cmd=restart_cmd,
            no_restart=no_restart,
            layout_max_zoom=layout_max_zoom,
            compute_serve_sha256=compute_serve_sha256,
        )
    finally:
        if installed_sigterm and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
        lock_fh.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Apply git paper/review/verification deltas incrementally into generation-stamped releases."
    )
    parser.add_argument(
        "--repo-root",
        default=os.environ.get("A4B_BUILD_REPO_ROOT") or os.environ.get("A4B_SUBMIT_REPO_ROOT"),
        help="Path to local git checkout",
    )
    parser.add_argument(
        "--deploy-root",
        default=os.environ.get("A4B_DEPLOY_ROOT"),
        help="Deployment root directory holding releases/, current, and status.json",
    )
    parser.add_argument(
        "--state-dir",
        default=os.environ.get("A4B_STATE_DIR", ""),
        help=f"Persistent state directory (default: <deploy-root>/{DEFAULT_STATE_DIRNAME})",
    )
    parser.add_argument("--bootstrap", action="store_true", help="Rebuild persistent incremental stores from full corpus")
    parser.add_argument("--force-full", action="store_true", help="Require a full build via build_local_site.py")
    parser.add_argument(
        "--allow-full-fallback",
        action="store_true",
        help="Invoke build_local_site.py when code/schema/registry files changed or --force-full is set",
    )
    parser.add_argument(
        "--allow-non-data-advance",
        action="store_true",
        help="Proceed incrementally and advance state when non-data paths changed",
    )
    parser.add_argument(
        "--python",
        default=os.environ.get("A4B_BUILD_PYTHON", ""),
        help="Explicit build venv Python interpreter used only for --allow-full-fallback",
    )
    parser.add_argument(
        "--registry-index",
        default=os.environ.get("A4B_REGISTRY_INDEX", ""),
        help="Optional path to registry_v1.sqlite (env A4B_REGISTRY_INDEX)",
    )
    parser.add_argument("--skip-venv-link", action="store_true", help="Skip linking venv into staged release")
    parser.add_argument("--no-smoke-test", action="store_true", help="Skip loopback a4b.server /health smoke check")
    parser.add_argument(
        "--smoke-port",
        type=int,
        default=None,
        help="Optional loopback port for /health smoke check (default: ephemeral port)",
    )
    parser.add_argument(
        "--smoke-timeout",
        type=int,
        default=DEFAULT_SMOKE_TIMEOUT,
        help=f"Smoke check timeout in seconds (default: {DEFAULT_SMOKE_TIMEOUT})",
    )
    parser.add_argument(
        "--views-dir",
        default=os.environ.get("A4B_VIEWS_DIR", ""),
        help="Optional open-core views directory for cold streaming bootstrap open_targets_derived",
    )
    parser.add_argument(
        "--serve-python",
        default=os.environ.get("A4B_SERVE_PYTHON", ""),
        help="Optional server venv Python interpreter (auto-discovers <current>/venv/bin/python when absent)",
    )
    parser.add_argument("--site-url", default=os.environ.get("A4B_SITE_URL", DEFAULT_SITE_URL))
    parser.add_argument("--github-repo", default=os.environ.get("A4B_GITHUB_REPO", DEFAULT_GITHUB_REPO))
    parser.add_argument("--keep-releases", type=int, default=DEFAULT_KEEP_RELEASES)
    parser.add_argument("--step-timeout", type=int, default=DEFAULT_STEP_TIMEOUT)
    parser.add_argument("--layout-max-zoom", type=int, default=6)
    parser.add_argument("--restart-cmd", default=None)
    parser.add_argument("--no-restart", action="store_true", help="Skip restarting a4b-server.service")
    parser.add_argument(
        "--compute-serve-sha256",
        action="store_true",
        help="Compute and verify map/a4b_map.sqlite.sha256 sidecar",
    )
    parser.add_argument("--lock-file", default=None)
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
        rc, result = run_incremental_update(
            args.repo_root,
            args.deploy_root,
            state_dir=args.state_dir or None,
            bootstrap=args.bootstrap,
            force_full=args.force_full,
            allow_full_fallback=args.allow_full_fallback,
            allow_non_data_advance=args.allow_non_data_advance,
            python_bin=args.python or None,
            registry_index=args.registry_index or None,
            skip_venv_link=args.skip_venv_link,
            no_smoke_test=args.no_smoke_test,
            smoke_port=args.smoke_port,
            smoke_timeout=args.smoke_timeout,
            views_dir=args.views_dir or None,
            serve_python=args.serve_python or None,
            site_url=args.site_url,
            github_repo=args.github_repo,
            keep_releases=args.keep_releases,
            step_timeout=args.step_timeout,
            restart_cmd=restart_cmd,
            no_restart=args.no_restart,
            lock_file=args.lock_file,
            layout_max_zoom=args.layout_max_zoom,
            compute_serve_sha256=args.compute_serve_sha256,
        )
    except (IncrementalUpdateError, OSError, ValueError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, indent=2, sort_keys=True))
        return 1

    print(json.dumps(result, indent=2, sort_keys=True))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
