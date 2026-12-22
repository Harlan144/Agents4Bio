"""Content-addressed SQLite build cache for incremental site exports and static builds.

Stores only zlib-compressed JSON payloads (no pickle) inside `<cache_dir>/build_cache_v1.sqlite`.
Refuses symlinked cache directories or files and fails loudly on corrupt databases or unwritable paths.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
import zlib

from a4b._sqlite import sqlite3

BUILD_CACHE_FILENAME = "build_cache_v1.sqlite"
BUILD_CACHE_FORMAT_VERSION = "a4b-build-cache-v2"

_VALID_TABLES = frozenset({
    "parsed_entries",
    "paper_meta",
    "paper_shards",
    "git_first_commits",
    "review_state",
    "verif_state",
    "claims_hashes",
})

_SIDECAR_SUFFIXES = ("", "-wal", "-shm", "-journal")


def _check_no_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"{label} must not be a symbolic link: {path}")


def _encode_json_zlib(obj: Any) -> bytes:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return zlib.compress(raw, level=1)


def _decode_json_zlib(blob: bytes) -> Any:
    return json.loads(zlib.decompress(blob).decode("utf-8"))


def sha256_bytes_chunks(parts: list[bytes]) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(str(len(p)).encode("ascii"))
        h.update(b"\0")
        h.update(p)
        h.update(b"\0")
    return h.hexdigest()


def _cache_db_error(db_path: Path, exc: sqlite3.DatabaseError) -> ValueError:
    msg = str(exc).lower()
    if isinstance(exc, sqlite3.OperationalError) and ("locked" in msg or "busy" in msg):
        return ValueError(f"build cache is busy/locked by another process {db_path}: {exc}")
    return ValueError(f"corrupt build cache {db_path}: {exc}")


def git_first_commits_env_digest() -> str:
    """Hash the actual imported modules that compute git timestamps and quest completions."""
    from a4b import _common, contributors, quests, schema_v02

    h = hashlib.sha256()
    h.update(b"a4b-git-first-commits-v2\0")
    module_paths = [
        Path(__file__).resolve(),
        Path(_common.__file__).resolve(),
        Path(quests.__file__).resolve(),
        Path(schema_v02.__file__).resolve(),
        Path(contributors.__file__).resolve(),
    ]
    for p in module_paths:
        if p.is_symlink() or not p.is_file():
            raise ValueError(f"expected regular module file for cache digest: {p}")
        raw = p.read_bytes()
        h.update(p.name.encode("utf-8") + b"\0" + str(len(raw)).encode("ascii") + b"\0")
        h.update(raw)
    return h.hexdigest()


class BuildCache:
    """Transactional SQLite cache scoped to a non-symlink directory."""

    def __init__(self, cache_dir: str | Path) -> None:
        self.cache_dir = Path(cache_dir)
        _check_no_symlink(self.cache_dir, "cache_dir")
        if self.cache_dir.exists() and not self.cache_dir.is_dir():
            raise ValueError(f"cache_dir must be a directory: {self.cache_dir}")
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        self.db_path = self.cache_dir / BUILD_CACHE_FILENAME
        for suffix in _SIDECAR_SUFFIXES:
            candidate = Path(str(self.db_path) + suffix)
            _check_no_symlink(candidate, "cache_dir database")
        if self.db_path.exists() and not self.db_path.is_file():
            raise ValueError(f"cache_dir database must be a regular file: {self.db_path}")

        try:
            self._conn = sqlite3.connect(self.db_path)
            self._conn.execute("PRAGMA journal_mode = DELETE")
            self._conn.execute("PRAGMA synchronous = NORMAL")
            self._conn.execute("PRAGMA temp_store = MEMORY")
            self._conn.execute("PRAGMA cache_size = -65536")
            self._init_schema()
        except sqlite3.DatabaseError as exc:
            self.close()
            raise _cache_db_error(self.db_path, exc) from exc

    def _init_schema(self) -> None:
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'format_version'"
        ).fetchone()
        if row is None or row[0] != BUILD_CACHE_FORMAT_VERSION:
            for tbl in sorted(_VALID_TABLES):
                self._conn.execute(f"DROP TABLE IF EXISTS {tbl}")
            self._conn.execute("DELETE FROM meta")
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES ('format_version', ?)",
                (BUILD_CACHE_FORMAT_VERSION,),
            )
        for tbl in sorted(_VALID_TABLES):
            self._conn.execute(
                f"CREATE TABLE IF NOT EXISTS {tbl} (key TEXT PRIMARY KEY, payload BLOB NOT NULL)"
            )
        self._conn.commit()

    def ensure_namespace_digest(self, table: str, digest: str) -> bool:
        """Return True if the existing namespace digest matched; otherwise clear `table` and update digest."""
        if table not in _VALID_TABLES:
            raise ValueError(f"unknown build cache table {table!r}")
        meta_key = f"env:{table}"
        try:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key = ?",
                (meta_key,),
            ).fetchone()
            if row is not None and row[0] == digest:
                return True
            self._conn.execute(f"DELETE FROM {table}")
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                (meta_key, digest),
            )
            self._conn.commit()
            return False
        except sqlite3.DatabaseError as exc:
            raise _cache_db_error(self.db_path, exc) from exc

    def get_json(self, table: str, key: str) -> Any | None:
        if table not in _VALID_TABLES:
            raise ValueError(f"unknown build cache table {table!r}")
        try:
            row = self._conn.execute(
                f"SELECT payload FROM {table} WHERE key = ?",
                (key,),
            ).fetchone()
        except sqlite3.DatabaseError as exc:
            raise _cache_db_error(self.db_path, exc) from exc
        if row is None:
            return None
        try:
            return _decode_json_zlib(row[0])
        except (zlib.error, UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"corrupt build cache entry {table}[{key[:12]}]: {exc}") from exc

    def get_many_json(self, table: str, keys: list[str]) -> dict[str, Any]:
        if table not in _VALID_TABLES:
            raise ValueError(f"unknown build cache table {table!r}")
        if not keys:
            return {}
        out: dict[str, Any] = {}
        try:
            for i in range(0, len(keys), 500):
                chunk = keys[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT key, payload FROM {table} WHERE key IN ({placeholders})",
                    chunk,
                ).fetchall()
                for k, blob in rows:
                    try:
                        out[k] = _decode_json_zlib(blob)
                    except (zlib.error, UnicodeDecodeError, ValueError) as exc:
                        raise ValueError(f"corrupt build cache entry {table}[{str(k)[:12]}]: {exc}") from exc
        except sqlite3.DatabaseError as exc:
            raise _cache_db_error(self.db_path, exc) from exc
        return out

    def put_json(self, table: str, key: str, obj: Any) -> None:
        self.put_many_json(table, [(key, obj)])

    def put_many_json(self, table: str, items: list[tuple[str, Any]]) -> None:
        if table not in _VALID_TABLES:
            raise ValueError(f"unknown build cache table {table!r}")
        if not items:
            return
        try:
            encoded = [(k, _encode_json_zlib(obj)) for k, obj in items]
            self._conn.executemany(
                f"INSERT OR REPLACE INTO {table}(key, payload) VALUES (?, ?)",
                encoded,
            )
            self._conn.commit()
        except sqlite3.DatabaseError as exc:
            raise _cache_db_error(self.db_path, exc) from exc

    def prune(self, table: str, keep_keys: set[str]) -> int:
        if table not in _VALID_TABLES:
            raise ValueError(f"unknown build cache table {table!r}")
        try:
            existing = [r[0] for r in self._conn.execute(f"SELECT key FROM {table}").fetchall()]
            stale = [k for k in existing if k not in keep_keys]
            if not stale:
                return 0
            for i in range(0, len(stale), 500):
                chunk = stale[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(f"DELETE FROM {table} WHERE key IN ({placeholders})", chunk)
            self._conn.commit()
            return len(stale)
        except sqlite3.DatabaseError as exc:
            raise _cache_db_error(self.db_path, exc) from exc

    def close(self) -> None:
        conn = getattr(self, "_conn", None)
        if conn is not None:
            try:
                conn.close()
            finally:
                self._conn = None  # type: ignore[assignment]

    def __enter__(self) -> "BuildCache":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def collect_paper_first_commit_timestamps_cached(
    papers_root: Path | None,
    cache_dir: str | Path | None,
    *,
    include_bare_rel: bool = False,
) -> tuple[dict[str, int], bool]:
    """Cached incremental wrapper around `collect_paper_first_commit_timestamps`."""
    from a4b._common import collect_paper_first_commit_timestamps, safe_entry_rel
    import subprocess

    if cache_dir is None:
        return collect_paper_first_commit_timestamps(papers_root, include_bare_rel=include_bare_rel)
    if papers_root is None or not papers_root.is_dir() or papers_root.is_symlink():
        return {}, False

    try:
        rev = subprocess.run(
            ["git", "-C", str(papers_root), "rev-parse", "--show-toplevel", "--is-shallow-repository", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}, False
    if rev.returncode != 0:
        return {}, False
    lines = [ln.strip() for ln in rev.stdout.splitlines() if ln.strip()]
    if len(lines) < 3:
        return {}, False
    toplevel = Path(lines[0]).resolve()
    if lines[1].lower() == "true":
        return {}, False
    resolved_pr = papers_root.resolve()
    if not resolved_pr.is_relative_to(toplevel):
        return {}, False
    cur_head = lines[2]
    rel_pr = resolved_pr.relative_to(toplevel).as_posix()
    pathspec = "." if rel_pr in ("", ".") else rel_pr
    prefix = "" if pathspec == "." else f"{pathspec}/"
    cache_key = f"bare={int(include_bare_rel)}:{rel_pr}"

    git_env_digest = git_first_commits_env_digest()
    with BuildCache(cache_dir) as bc:
        bc.ensure_namespace_digest("git_first_commits", git_env_digest)
        cached = bc.get_json("git_first_commits", cache_key)
        if isinstance(cached, dict) and isinstance(cached.get("head"), str) and isinstance(cached.get("timestamps"), dict):
            old_head = cached["head"]
            if old_head == cur_head:
                return {str(k): int(v) for k, v in cached["timestamps"].items()}, True
            anc = subprocess.run(
                ["git", "-C", str(toplevel), "merge-base", "--is-ancestor", old_head, cur_head],
                capture_output=True,
                timeout=5,
                check=False,
            )
            if anc.returncode == 0:
                diff = subprocess.run(
                    ["git", "-C", str(toplevel), "diff", "--name-status", "-M", old_head, cur_head, "--", pathspec],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                if diff.returncode == 0:
                    can_incr = True
                    for raw_ln in diff.stdout.splitlines():
                        if not raw_ln.endswith("/paper.yaml") and raw_ln.split("\t")[-1] != "paper.yaml":
                            continue
                        status = raw_ln.split("\t", 1)[0]
                        if status.startswith(("R", "D", "C")):
                            can_incr = False
                            break
                    if can_incr:
                        inc_log = subprocess.run(
                            [
                                "git",
                                "-C",
                                str(toplevel),
                                "log",
                                "-M",
                                "--diff-filter=A",
                                "--format=%ct",
                                "--name-only",
                                f"{old_head}..{cur_head}",
                                "--",
                                pathspec,
                            ],
                            capture_output=True,
                            text=True,
                            timeout=10,
                            check=False,
                        )
                        if inc_log.returncode == 0:
                            timestamps = {str(k): int(v) for k, v in cached["timestamps"].items()}
                            current_ts: int | None = None
                            for raw_line in inc_log.stdout.splitlines():
                                line = raw_line.strip()
                                if not line:
                                    continue
                                if line.isdigit():
                                    current_ts = int(line)
                                    continue
                                if current_ts is None:
                                    continue
                                if prefix:
                                    if not line.startswith(prefix):
                                        continue
                                    sub = line[len(prefix):]
                                else:
                                    sub = line
                                parts = sub.split("/")
                                if len(parts) < 2 or parts[-1] != "paper.yaml":
                                    continue
                                rel_dir = "/".join(parts[:-1])
                                raw_erel = f"papers/{rel_dir}"
                                erel = safe_entry_rel(raw_erel)
                                if erel is None:
                                    continue
                                if include_bare_rel and erel != raw_erel:
                                    continue
                                keys = (rel_dir, erel) if include_bare_rel else (erel,)
                                for k in keys:
                                    prev = timestamps.get(k)
                                    if prev is None or current_ts < prev:
                                        timestamps[k] = current_ts
                            bc.put_json("git_first_commits", cache_key, {"head": cur_head, "timestamps": timestamps})
                            return timestamps, True

        timestamps, ok = collect_paper_first_commit_timestamps(papers_root, include_bare_rel=include_bare_rel)
        if ok:
            bc.put_json("git_first_commits", cache_key, {"head": cur_head, "timestamps": timestamps})
        return timestamps, ok
