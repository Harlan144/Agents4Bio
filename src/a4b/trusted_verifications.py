"""Post-merge trusted writer for `trusted_verifications/<paper_id>.claims.json` (KAN-269)."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Any
import subprocess

from a4b import check_paper
from a4b.claims_hash import ClaimsHashError, claims_content_sha256
from a4b.schema_v02 import safe_yaml_load
from a4b.verification import (
    _HEX64_RE,
    _SAFE_PAPER_ID_RE,
    TRUSTED_VERIFICATIONS_DIRNAME,
    VERIFICATION_SCHEMA_VERSION,
    remove_claim_verifications,
)

_ZERO_SHA = "0" * 40
_GIT_REF_RE = re.compile(r"^[A-Za-z0-9._/~^{}-]+$")
_OPEN_ACCESS = "open_access_reuse"
_NO_REUSE_ACCESS = "free_to_read_no_reuse"
_CLOSED_ACCESS = "closed_access"
DEFAULT_MAX_RUNTIME_SECONDS = 1200.0


def parse_paper_ids_arg(raw_values: list[str]) -> list[str]:
    """Parse space- and comma-separated paper IDs, validating each against safe ID rules."""
    seen: set[str] = set()
    ids: list[str] = []
    for raw in raw_values:
        for token in re.split(r"[\s,]+", raw.strip()):
            if not token:
                continue
            if token in (".", "..") or not _SAFE_PAPER_ID_RE.fullmatch(token):
                raise ValueError(f"unsafe or invalid paper_id: {token!r}")
            if token not in seen:
                seen.add(token)
                ids.append(token)
    return ids


def _validate_git_ref(ref: str, label: str) -> str:
    if not isinstance(ref, str) or not ref or ref.startswith("-") or not _GIT_REF_RE.fullmatch(ref):
        raise ValueError(f"invalid {label}: {ref!r}")
    return ref


def _run_check_paper(
    entry_dir: Path,
    verifications_dir: Path,
    *,
    verify_licence: bool = True,
) -> tuple[int, dict[str, Any]]:
    argv = [str(entry_dir), "--verifications-dir", str(verifications_dir), "--json"]
    if verify_licence:
        argv.append("--verify-licence")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = check_paper.main(argv)
    raw = buf.getvalue().strip()
    if not raw:
        raise RuntimeError(f"check-paper produced empty output for {entry_dir} (exit {rc})")
    out = json.loads(raw)
    if not isinstance(out, dict):
        raise RuntimeError(f"check-paper produced non-object JSON for {entry_dir}")
    return rc, out


def discover_changed_papers(
    repo_root: Path,
    before: str | None,
    after: str | None,
    *,
    papers_root: Path | None = None,
) -> tuple[list[Path], list[str]]:
    """Return `(existing_paper_dirs, deleted_paper_ids)` touched between `before` and `after`."""
    root = Path(repo_root)
    p_root = Path(papers_root) if papers_root is not None else (root / "papers")
    after_ref = _validate_git_ref(after or "HEAD", "after ref")
    if before is None or before == _ZERO_SHA:
        cmd = ["git", "-C", str(root), "diff-tree", "--no-commit-id", "-z", "--name-only", "-r", "--no-renames", after_ref]
    else:
        before_ref = _validate_git_ref(before, "before ref")
        cmd = ["git", "-C", str(root), "diff", "-z", "--name-only", "--no-renames", before_ref, after_ref]
    proc = subprocess.run(cmd, capture_output=True, check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git diff failed ({proc.returncode}): {err}")

    raw_paths = [p for p in proc.stdout.decode("utf-8", errors="strict").split("\0") if p]
    seen_folders: set[tuple[str, str]] = set()
    target_dirs: list[Path] = []
    deleted_ids: list[str] = []

    for rel in raw_paths:
        parts = rel.split("/")
        if len(parts) < 4 or parts[0] != "papers":
            continue
        shard, pid = parts[1], parts[2]
        if (
            shard in (".", "..")
            or pid in (".", "..")
            or not _SAFE_PAPER_ID_RE.fullmatch(shard)
            or not _SAFE_PAPER_ID_RE.fullmatch(pid)
            or shard != pid[:7]
        ):
            raise ValueError(f"invalid paper entry path in git diff: {rel!r}")
        key = (shard, pid)
        if key in seen_folders:
            continue
        seen_folders.add(key)
        folder = p_root / shard / pid
        if folder.is_symlink():
            raise ValueError(f"paper folder must not be a symbolic link: {folder}")
        if folder.is_dir():
            target_dirs.append(folder)
        elif not folder.exists():
            deleted_ids.append(pid)

    return sorted(target_dirs), sorted(deleted_ids)


def discover_all_papers(papers_root: Path) -> list[Path]:
    """Discover all `papers/<shard>/<paper_id>` entry directories under `papers_root`."""
    p_root = Path(papers_root)
    if p_root.is_symlink():
        raise ValueError(f"papers_root must not be a symbolic link: {p_root}")
    if not p_root.is_dir():
        raise FileNotFoundError(f"papers_root missing: {p_root}")

    dirs: list[Path] = []
    for shard_dir in sorted(p_root.iterdir()):
        if shard_dir.is_symlink():
            raise ValueError(f"shard directory must not be a symbolic link: {shard_dir}")
        if not shard_dir.is_dir():
            continue
        for paper_dir in sorted(shard_dir.iterdir()):
            if paper_dir.is_symlink():
                raise ValueError(f"paper directory must not be a symbolic link: {paper_dir}")
            if not paper_dir.is_dir():
                continue
            if (paper_dir / "paper.yaml").exists() or (paper_dir / "claims.yaml").exists():
                dirs.append(paper_dir)
    return dirs


def resolve_paper_id_dirs(
    papers_root: Path,
    paper_ids: list[str],
    *,
    missing_ok: bool = False,
) -> list[Path] | tuple[list[Path], list[str]]:
    """Resolve explicit `paper_ids` to `papers/<paper_id[:7]>/<paper_id>` directories."""
    p_root = Path(papers_root)
    if p_root.is_symlink():
        raise ValueError(f"papers_root must not be a symbolic link: {p_root}")
    dirs: list[Path] = []
    missing: list[str] = []
    for pid in paper_ids:
        if pid in (".", "..") or not _SAFE_PAPER_ID_RE.fullmatch(pid):
            raise ValueError(f"unsafe or invalid paper_id: {pid!r}")
        folder = p_root / pid[:7] / pid
        if folder.is_symlink():
            raise ValueError(f"paper directory must not be a symbolic link: {folder}")
        if not folder.is_dir():
            if folder.exists() or not missing_ok:
                raise FileNotFoundError(f"paper directory not found for {pid!r}: {folder}")
            missing.append(pid)
            continue
        dirs.append(folder)
    if missing_ok:
        return dirs, missing
    return dirs


def _entry_metadata(entry_dir: Path) -> tuple[str | None, str | None, str | None, list[str]]:
    """Read `(paper_id, access_status, claims_content_sha256, parse_errors)` without silent skips."""
    paper_id: str | None = None
    access_status: str | None = None
    claims_sha: str | None = None
    errors: list[str] = []

    ppath = entry_dir / "paper.yaml"
    if ppath.is_symlink():
        raise ValueError(f"paper.yaml must not be a symbolic link: {ppath}")
    if ppath.is_file():
        try:
            raw_paper = ppath.read_text(encoding="utf-8")
            pdoc = safe_yaml_load(raw_paper)
        except Exception as exc:
            errors.append(f"paper.yaml parse error: {type(exc).__name__}: {exc}")
            pdoc = None
        if isinstance(pdoc, dict):
            pid = pdoc.get("paper_id")
            if isinstance(pid, str) and pid:
                paper_id = pid
            acc = pdoc.get("access_status")
            if isinstance(acc, str) and acc:
                access_status = acc

    cpath = entry_dir / "claims.yaml"
    if cpath.is_symlink():
        raise ValueError(f"claims.yaml must not be a symbolic link: {cpath}")
    if cpath.is_file():
        raw_claims = cpath.read_bytes()
        try:
            claims_sha = claims_content_sha256(raw_claims)
        except ClaimsHashError as exc:
            errors.append(f"claims.yaml hash error: {exc}")
            claims_sha = None

    return paper_id, access_status, claims_sha, errors


def _existing_artifact_doc(paper_id: str | None, verifications_dir: Path) -> dict[str, Any] | None:
    if not paper_id or not _SAFE_PAPER_ID_RE.fullmatch(paper_id):
        return None
    if verifications_dir.is_symlink():
        raise ValueError(f"verifications_dir must not be a symbolic link: {verifications_dir}")
    dest = verifications_dir / f"{paper_id}.claims.json"
    if dest.is_symlink():
        raise ValueError(f"verification artifact must not be a symbolic link: {dest}")
    if not dest.is_file():
        return None
    try:
        doc = json.loads(dest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(doc, dict) or doc.get("schema_version") != VERIFICATION_SCHEMA_VERSION:
        return None
    if doc.get("paper_id") != paper_id:
        return None
    h = doc.get("claims_content_sha256")
    if not isinstance(h, str) or not _HEX64_RE.fullmatch(h):
        return None
    return doc


def _existing_artifact_hash(paper_id: str | None, verifications_dir: Path) -> str | None:
    doc = _existing_artifact_doc(paper_id, verifications_dir)
    if doc is None:
        return None
    h = doc.get("claims_content_sha256")
    return h if isinstance(h, str) and _HEX64_RE.fullmatch(h) else None


def discover_reconcile_targets(
    papers_root: Path,
    verifications_dir: Path,
) -> tuple[list[Path], list[str], int]:
    """Find papers needing verification (missing/stale artifact) and deleted-paper artifacts to remove.

    Returns `(target_dirs, deleted_paper_ids, up_to_date_count)`.
    """
    all_dirs = discover_all_papers(papers_root)
    active_ids: set[str] = set()
    targets: list[Path] = []
    up_to_date = 0

    for edir in all_dirs:
        pid = edir.name
        if _SAFE_PAPER_ID_RE.fullmatch(pid):
            active_ids.add(pid)
        paper_id_meta, access_status, claims_sha, meta_errors = _entry_metadata(edir)
        doc = _existing_artifact_doc(pid, verifications_dir)
        if meta_errors or not paper_id_meta or paper_id_meta != pid:
            targets.append(edir)
            continue
        if access_status == _CLOSED_ACCESS:
            if (verifications_dir / f"{pid}.claims.json").exists() or (verifications_dir / f"{pid}.claims.json").is_symlink():
                targets.append(edir)
            else:
                up_to_date += 1
            continue
        if access_status not in (_OPEN_ACCESS, _NO_REUSE_ACCESS):
            targets.append(edir)
            continue
        if (
            doc is not None
            and claims_sha is not None
            and doc.get("claims_content_sha256") == claims_sha
            and doc.get("access_status") == access_status
        ):
            up_to_date += 1
        else:
            targets.append(edir)

    deleted_ids: list[str] = []
    if verifications_dir.is_dir():
        for path in sorted(verifications_dir.iterdir()):
            if path.is_symlink():
                raise ValueError(f"verification artifact must not be a symbolic link: {path}")
            if not path.is_file() or not path.name.endswith(".claims.json"):
                continue
            pid = path.name[: -len(".claims.json")]
            if not pid or pid in (".", "..") or not _SAFE_PAPER_ID_RE.fullmatch(pid):
                raise ValueError(f"unsafe verification artifact filename: {path}")
            if pid not in active_ids:
                deleted_ids.append(pid)

    return targets, sorted(deleted_ids), up_to_date


def _target_sort_key(
    edir: Path,
    vdir: Path,
    explicit_dirs: set[Path],
) -> tuple[int, int, float, str]:
    """Order explicit targets first, then stale artifacts, then unverified entries by mtime/path."""
    priority = 0 if edir in explicit_dirs else 1
    pid = edir.name
    art_path = vdir / f"{pid}.claims.json" if _SAFE_PAPER_ID_RE.fullmatch(pid) else None
    has_artifact = art_path is not None and not art_path.is_symlink() and art_path.is_file()
    artifact_tier = 0 if has_artifact else 1
    mtime = 0.0
    try:
        if has_artifact and art_path is not None:
            mtime = art_path.stat().st_mtime
        else:
            cpath = edir / "claims.yaml"
            ppath = edir / "paper.yaml"
            if cpath.is_file() and not cpath.is_symlink():
                mtime = cpath.stat().st_mtime
            elif ppath.is_file() and not ppath.is_symlink():
                mtime = ppath.stat().st_mtime
    except OSError:
        mtime = 0.0
    return priority, artifact_tier, mtime, str(edir)


def _rotate_non_explicit_targets(
    targets: list[Path],
    vdir: Path,
    explicit_dirs: set[Path],
) -> list[Path]:
    """When GITHUB_RUN_NUMBER is positive, rotate both stale-artifact and unverified tiers and alternate priority."""
    raw_run = os.environ.get("GITHUB_RUN_NUMBER", "").strip()
    if not raw_run:
        return targets
    try:
        run_num = int(raw_run)
    except ValueError:
        return targets
    if run_num <= 0:
        return targets

    explicit: list[Path] = []
    stale: list[Path] = []
    unverified: list[Path] = []
    for edir in targets:
        pid = edir.name
        art_path = vdir / f"{pid}.claims.json" if _SAFE_PAPER_ID_RE.fullmatch(pid) else None
        has_artifact = art_path is not None and not art_path.is_symlink() and art_path.is_file()
        if edir in explicit_dirs:
            explicit.append(edir)
        elif has_artifact:
            stale.append(edir)
        else:
            unverified.append(edir)
    stale.sort(key=lambda p: hashlib.sha256(f"{run_num}:{p.name}".encode("utf-8")).hexdigest())
    unverified.sort(key=lambda p: hashlib.sha256(f"{run_num}:{p.name}".encode("utf-8")).hexdigest())
    if run_num % 2 == 1:
        return explicit + stale + unverified
    return explicit + unverified + stale


def _write_bytes_atomic(dest: Path, raw: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=dest.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.replace(tmp_path, dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _restore_artifact_state(
    art_path: Path | None,
    before_exists: bool,
    before_bytes: bytes | None,
    vdir: Path,
    safe_cleanup_pid: str | None,
) -> None:
    if art_path is None:
        return
    if art_path.is_symlink():
        raise ValueError(f"verification artifact must not be a symbolic link: {art_path}")
    if before_exists:
        if before_bytes is None:
            return
        if not art_path.is_file() or art_path.read_bytes() != before_bytes:
            _write_bytes_atomic(art_path, before_bytes)
    elif safe_cleanup_pid and _SAFE_PAPER_ID_RE.fullmatch(safe_cleanup_pid):
        remove_claim_verifications(safe_cleanup_pid, vdir)


def _check_existing_preserved(
    effective_pid: str | None,
    safe_cleanup_pid: str | None,
    vdir: Path,
    before_hash: str | None,
    claims_sha: str | None,
    label: str,
    *,
    art_path: Path | None = None,
    before_exists: bool = False,
    before_bytes: bytes | None = None,
) -> bool:
    if not before_exists and before_hash is None:
        if art_path is not None and (art_path.is_file() or art_path.is_symlink()):
            _restore_artifact_state(art_path, False, None, vdir, safe_cleanup_pid)
        return False
    if not safe_cleanup_pid:
        return False
    resolved_art = art_path or (vdir / f"{safe_cleanup_pid}.claims.json")
    if resolved_art.is_symlink():
        raise ValueError(f"verification artifact must not be a symbolic link: {resolved_art}")
    after_bytes = resolved_art.read_bytes() if resolved_art.is_file() else None
    after_hash = _existing_artifact_hash(safe_cleanup_pid, vdir)
    bytes_changed = before_bytes is not None and after_bytes != before_bytes
    hash_changed = before_hash is not None and after_hash != before_hash
    if bytes_changed or hash_changed:
        _restore_artifact_state(resolved_art, True, before_bytes, vdir, safe_cleanup_pid)
        raise RuntimeError(
            f"{effective_pid}: existing verification artifact was unexpectedly altered during {label} run"
        )
    return claims_sha is not None and after_hash == claims_sha


def verify_and_write_paper(
    entry_dir: Path,
    verifications_dir: Path,
    *,
    verify_licence: bool = True,
) -> dict[str, Any]:
    """Run the trusted online check for one paper and update or preserve its verification artifact."""
    edir = Path(entry_dir)
    vdir = Path(verifications_dir)
    if vdir.is_symlink():
        raise ValueError(f"verifications_dir must not be a symbolic link: {vdir}")
    if edir.is_symlink():
        raise ValueError(f"entry_dir must not be a symbolic link: {edir}")

    paper_id_meta, access_status, claims_sha, meta_errors = _entry_metadata(edir)
    effective_pid = paper_id_meta or (edir.name if _SAFE_PAPER_ID_RE.fullmatch(edir.name) else None)
    safe_cleanup_pid = (
        edir.name
        if (edir.parent.parent.name == "papers" and _SAFE_PAPER_ID_RE.fullmatch(edir.name))
        else effective_pid
    )
    art_path = (
        vdir / f"{safe_cleanup_pid}.claims.json"
        if (safe_cleanup_pid and _SAFE_PAPER_ID_RE.fullmatch(safe_cleanup_pid))
        else None
    )
    if art_path is not None and art_path.is_symlink():
        raise ValueError(f"verification artifact must not be a symbolic link: {art_path}")
    before_exists = bool(art_path is not None and art_path.is_file())
    before_bytes = art_path.read_bytes() if (art_path is not None and before_exists) else None
    before_hash = _existing_artifact_hash(safe_cleanup_pid, vdir)

    try:
        rc, out = _run_check_paper(edir, vdir, verify_licence=verify_licence)
        result = str(out.get("result") or "error")

        if result == "passed":
            if access_status in (_OPEN_ACCESS, _NO_REUSE_ACCESS):
                if out.get("text_source") not in ("fetched", "cache"):
                    raise RuntimeError(
                        f"{effective_pid}: passed check had unexpected text_source {out.get('text_source')!r}"
                    )
                if not claims_sha or not _HEX64_RE.fullmatch(claims_sha):
                    raise ValueError(
                        f"{effective_pid}: refusing verification artifact without valid claims_content_sha256"
                    )
                artifact_path = vdir / f"{paper_id_meta}.claims.json"
                if artifact_path.is_symlink() or not artifact_path.is_file():
                    raise RuntimeError(f"{effective_pid}: verification artifact was not written at {artifact_path}")
                saved_doc = json.loads(artifact_path.read_text(encoding="utf-8"))
                if saved_doc.get("claims_content_sha256") != claims_sha:
                    raise RuntimeError(f"{effective_pid}: written artifact hash does not match claims.yaml")
                statuses = out.get("verification_status") or {}
                mv_count = sum(1 for st in statuses.values() if st == "machine_verified")
                uv_count = sum(1 for st in statuses.values() if st != "machine_verified")
                return {
                    "paper_id": paper_id_meta,
                    "entry_dir": str(edir),
                    "access_status": access_status,
                    "outcome": "written",
                    "result": result,
                    "text_source": out.get("text_source"),
                    "paper_source": out.get("paper_source"),
                    "claims_content_sha256": claims_sha,
                    "machine_verified": mv_count,
                    "unverified": uv_count,
                    "artifact": str(artifact_path),
                }
            if not before_exists:
                _restore_artifact_state(art_path, False, None, vdir, safe_cleanup_pid)
            return {
                "paper_id": effective_pid,
                "entry_dir": str(edir),
                "access_status": access_status,
                "outcome": "closed_access",
                "result": result,
            }

        if result == "not checked":
            if access_status == _CLOSED_ACCESS:
                if not before_exists:
                    _restore_artifact_state(art_path, False, None, vdir, safe_cleanup_pid)
                return {
                    "paper_id": effective_pid,
                    "entry_dir": str(edir),
                    "access_status": access_status,
                    "outcome": "skipped_closed_access",
                    "result": result,
                    "reason": out.get("reason"),
                }
            preserved = _check_existing_preserved(
                effective_pid,
                safe_cleanup_pid,
                vdir,
                before_hash,
                claims_sha,
                "not-checked",
                art_path=art_path,
                before_exists=before_exists,
                before_bytes=before_bytes,
            )
            return {
                "paper_id": effective_pid,
                "entry_dir": str(edir),
                "access_status": access_status,
                "outcome": "not_checked",
                "result": result,
                "reason": out.get("reason") or out.get("identity") or out.get("licence"),
                "preserved_existing": preserved,
            }

        if result == "refused":
            removed = False
            if safe_cleanup_pid and _SAFE_PAPER_ID_RE.fullmatch(safe_cleanup_pid):
                removed = remove_claim_verifications(safe_cleanup_pid, vdir) or before_exists or (before_hash is not None)
            rec = {
                "paper_id": effective_pid,
                "entry_dir": str(edir),
                "access_status": access_status,
                "outcome": "removed_on_failure" if removed else "refused",
                "result": result,
                "exit_code": rc,
                "errors": out.get("errors") or [],
                "removed_existing": removed,
            }
            if meta_errors:
                rec["metadata_errors"] = meta_errors
            return rec

        preserved = _check_existing_preserved(
            effective_pid,
            safe_cleanup_pid,
            vdir,
            before_hash,
            claims_sha,
            "error",
            art_path=art_path,
            before_exists=before_exists,
            before_bytes=before_bytes,
        )
        rec = {
            "paper_id": effective_pid,
            "entry_dir": str(edir),
            "access_status": access_status,
            "outcome": "error",
            "result": result if result == "error" else "error",
            "exit_code": rc,
            "error_type": out.get("error_type") or ("UnexpectedResult" if result != "error" else "CheckPaperError"),
            "message": out.get("message") or (f"unexpected check-paper result: {result!r}" if result != "error" else ""),
            "preserved_existing": preserved,
        }
        if meta_errors:
            rec["metadata_errors"] = meta_errors
        return rec
    except Exception:
        _restore_artifact_state(art_path, before_exists, before_bytes, vdir, safe_cleanup_pid)
        raise


def _snapshot_artifacts(vdir: Path) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    if not vdir.exists():
        return snap
    if vdir.is_symlink():
        raise ValueError(f"verifications_dir must not be a symbolic link: {vdir}")
    for path in sorted(vdir.iterdir()):
        if path.is_symlink():
            raise ValueError(f"verification artifact must not be a symbolic link: {path}")
        if path.is_file() and path.name.endswith(".claims.json"):
            pid = path.name[: -len(".claims.json")]
            snap[pid] = path.read_bytes()
    return snap


def _write_stage_bundle(stage_dir: Path, vdir: Path, updated: list[str], removed: list[str]) -> None:
    sdir = Path(stage_dir)
    if sdir.is_symlink():
        raise ValueError(f"stage_dir must not be a symbolic link: {sdir}")
    if sdir.exists():
        shutil.rmtree(sdir)
    files_dir = sdir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    for pid in updated:
        src = vdir / f"{pid}.claims.json"
        if src.is_symlink() or not src.is_file():
            raise ValueError(f"missing staged artifact source: {src}")
        shutil.copy2(src, files_dir / f"{pid}.claims.json")
    manifest = {
        "schema_version": 1,
        "updated": updated,
        "removed": removed,
    }
    fd, tmp_name = tempfile.mkstemp(prefix=".manifest.", suffix=".tmp", dir=sdir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        os.replace(tmp_path, sdir / "manifest.json")
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def run_trusted_verifications(
    *,
    repo_root: Path = Path("."),
    papers_root: Path | None = None,
    verifications_dir: Path | None = None,
    before: str | None = None,
    after: str | None = None,
    paper_ids: list[str] | None = None,
    paper_dirs: list[Path] | None = None,
    all_papers: bool = False,
    reconcile: bool = False,
    stage_dir: Path | None = None,
    verify_licence: bool = True,
    max_runtime_seconds: float | None = None,
) -> dict[str, Any]:
    """Run trusted machine grounding for selected papers and return a structured report."""
    started = time.monotonic()
    root = Path(repo_root)
    p_root = Path(papers_root) if papers_root is not None else (root / "papers")
    vdir = Path(verifications_dir) if verifications_dir is not None else (root / TRUSTED_VERIFICATIONS_DIRNAME)
    if vdir.is_symlink():
        raise ValueError(f"verifications_dir must not be a symbolic link: {vdir}")

    before_snapshot = _snapshot_artifacts(vdir)

    target_set: dict[Path, None] = {}
    explicit_dirs: set[Path] = set()
    deleted_set: set[str] = set()
    up_to_date_count = 0

    if paper_dirs:
        for p in paper_dirs:
            path = Path(p)
            target_set[path] = None
            explicit_dirs.add(path)
    elif paper_ids:
        found_dirs, missing_ids = resolve_paper_id_dirs(p_root, paper_ids, missing_ok=True)
        for p in found_dirs:
            target_set[p] = None
            explicit_dirs.add(p)
        deleted_set.update(missing_ids)
    elif all_papers:
        for p in discover_all_papers(p_root):
            target_set[p] = None
    elif before is not None or after is not None:
        changed, deleted = discover_changed_papers(root, before, after, papers_root=p_root)
        for p in changed:
            target_set[p] = None
            explicit_dirs.add(p)
        deleted_set.update(deleted)
    elif not reconcile:
        reconcile = True

    if reconcile:
        rec_targets, rec_deleted, up_to_date_count = discover_reconcile_targets(p_root, vdir)
        for p in rec_targets:
            target_set[p] = None
        deleted_set.update(rec_deleted)

    targets = sorted(target_set, key=lambda p: _target_sort_key(p, vdir, explicit_dirs))
    targets = _rotate_non_explicit_targets(targets, vdir, explicit_dirs)
    deleted_ids = sorted(deleted_set)

    removed_deleted: list[str] = []
    for pid in deleted_ids:
        if remove_claim_verifications(pid, vdir):
            removed_deleted.append(pid)

    records: list[dict[str, Any]] = []
    deferred_count = 0
    budget = max_runtime_seconds if (max_runtime_seconds is not None and max_runtime_seconds > 0) else None
    for idx, edir in enumerate(targets):
        if budget is not None and (time.monotonic() - started) >= budget:
            deferred_count = len(targets) - idx
            break
        try:
            rec = verify_and_write_paper(edir, vdir, verify_licence=verify_licence)
        except Exception as exc:
            pid = edir.name if _SAFE_PAPER_ID_RE.fullmatch(edir.name) else str(edir)
            rec = {
                "paper_id": pid,
                "entry_dir": str(edir),
                "outcome": "error",
                "result": "error",
                "error_type": type(exc).__name__,
                "message": str(exc),
            }
        records.append(rec)

    after_snapshot = _snapshot_artifacts(vdir)
    updated_artifacts = sorted(
        pid for pid, raw in after_snapshot.items() if pid not in before_snapshot or before_snapshot[pid] != raw
    )
    removed_artifacts = sorted(pid for pid in before_snapshot if pid not in after_snapshot)

    if stage_dir is not None:
        _write_stage_bundle(Path(stage_dir), vdir, updated_artifacts, removed_artifacts)

    has_refusal_or_error = any(r["outcome"] in ("refused", "removed_on_failure", "error") for r in records)
    has_not_checked = any(r["outcome"] == "not_checked" for r in records)
    if has_refusal_or_error:
        exit_code = 1
    elif has_not_checked or deferred_count > 0:
        exit_code = 2
    else:
        exit_code = 0

    return {
        "targets_count": len(targets),
        "processed_count": len(records),
        "deferred_count": deferred_count,
        "budget_exhausted": deferred_count > 0,
        "reconcile_up_to_date_count": up_to_date_count,
        "deleted_papers_cleaned": removed_deleted,
        "updated_artifacts": updated_artifacts,
        "removed_artifacts": removed_artifacts,
        "has_changes": bool(updated_artifacts or removed_artifacts),
        "written_count": sum(1 for r in records if r["outcome"] == "written"),
        "skipped_closed_access_count": sum(1 for r in records if r["outcome"] in ("skipped_closed_access", "closed_access")),
        "not_checked_count": sum(1 for r in records if r["outcome"] == "not_checked"),
        "refused_count": sum(1 for r in records if r["outcome"] in ("refused", "removed_on_failure")),
        "error_count": sum(1 for r in records if r["outcome"] == "error"),
        "exit_code": exit_code,
        "papers": records,
    }
