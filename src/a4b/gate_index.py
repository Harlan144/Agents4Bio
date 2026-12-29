"""Compact pre-computed SQLite corpus index for incremental paper-gate dry runs (KAN-291)."""

from __future__ import annotations

import collections
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any
import zlib

from a4b._sqlite import sqlite3
from a4b.claim_identity import (
    _DATASET_WORD_RE,
    _UNICODE_ASCII_FOLD_CHARS,
    _dataset_id_pattern,
    claim_end,
    claim_link_key,
    claim_node,
)
from a4b.contributors import _entry_contributor_key
from a4b.normaliser import CURRENT_VERSIONS, _UNSET, entry_version, read_entry
from a4b.registry import Registry, find_repo_root
from a4b.schema_v02 import ENTRY_FILES as V02_ENTRY_FILES, fixed_list, qualified_id, safe_yaml_load
from a4b.site import _entry_claims_map_rows
from a4b.confirmations import paper_confirmation_verdicts
from a4b.verification import (
    DEFAULT_VERIFICATION_STATUS,
    paper_claim_verdicts,
    read_machine_verifications,
    resolve_papers_verification_statuses,
    resolve_verifications_dir,
)

CORPUS_INDEX_VERSION = "a4b-gate-corpus-index-v4"
CORPUS_INDEX_ENV = "A4B_GATE_CORPUS_INDEX"
_CORPUS_INDEX_FILENAME = "gate_corpus_index.sqlite"

_INDEX_EXTRA_MODULES = (
    "src/a4b/claim_identity.py",
    "src/a4b/claims_hash.py",
    "src/a4b/compiler.py",
    "src/a4b/concepts.py",
    "src/a4b/data_tables.py",
    "src/a4b/gate_index.py",
    "src/a4b/map_postprocess.py",
    "src/a4b/map_sqlite.py",
    "src/a4b/reviews.py",
    "src/a4b/verification.py",
    "web/build.py",
    "web/concept_pages.py",
    "web/contributor_pages.py",
    "web/desk_pages.py",
    "web/disease_pages.py",
    "web/home_pages.py",
    "web/info_pages.py",
    "web/live_pages.py",
    "web/map_network.py",
    "web/map_pages.py",
    "web/paper_pages.py",
    "web/papers_pages.py",
    "web/points_pages.py",
    "web/quests_pages.py",
    "web/site_common.py",
    "web/site_data.py",
)
_ENTRY_FINGERPRINT_FILES = ("paper.yaml", "experiments.yaml", "claims.yaml", "links.yaml", "data.yaml")
_ENTRY_FINGERPRINT_SUBDIRS = ("reviews", "reproductions")
_SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")
_SQL_CHUNK = 400


def _norm_doi(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    s = re.sub(r"(?i)^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value.strip())
    return s.lower() or None


def _as_str_id(value: Any) -> str | None:
    if value is None or isinstance(value, (bool, dict, list)):
        return None
    s = str(value).strip()
    return s or None


def _contributor_slug(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_")
    if not cleaned or not re.match(r"^[a-z0-9]", cleaned):
        cleaned = "contributor"
    base = cleaned[:64].rstrip("-_") or "contributor"
    if base != name.lower() or not _SAFE_SLUG_RE.fullmatch(base):
        digest = hashlib.sha256(name.casefold().encode("utf-8")).hexdigest()[:8]
        slug = f"{base[:55].rstrip('-_') or 'contributor'}-{digest}"
    else:
        slug = base
    if not _SAFE_SLUG_RE.fullmatch(slug):
        digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:10]
        slug = f"contributor-{digest}"
    return slug


def _check_no_symlinks_to(target: Path, stop_at: Path | None = None) -> None:
    cur = target
    while True:
        if cur.is_symlink():
            raise ValueError(f"corpus index path must not use a symbolic link: {cur}")
        if stop_at is not None and cur == stop_at:
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent


def default_corpus_index_path(repo_root: Path) -> Path:
    """Return the default SQLite corpus index path (honouring A4B_GATE_CORPUS_INDEX when set)."""
    override = os.environ.get(CORPUS_INDEX_ENV, "").strip()
    if override:
        raw = Path(override)
        _check_no_symlinks_to(raw)
        if raw.exists() and raw.is_dir():
            raise ValueError(f"{CORPUS_INDEX_ENV} must point to a file, not a directory: {raw}")
        return raw
    base = repo_root / "registry" / "build"
    _check_no_symlinks_to(base / _CORPUS_INDEX_FILENAME, stop_at=repo_root)
    return base / _CORPUS_INDEX_FILENAME


def corpus_index_env_digest(repo_root: Path, reg: Registry) -> str:
    """Digest covering registry, schemas, and validation/export/build code."""
    from a4b.site import _entry_cache_env_digest

    base = _entry_cache_env_digest(repo_root, reg)
    h = hashlib.sha256()
    h.update(CORPUS_INDEX_VERSION.encode("utf-8"))
    h.update(b"\0" + base.encode("ascii"))
    code_root = repo_root if (repo_root / "src" / "a4b" / "site.py").is_file() else find_repo_root()
    for rel_mod in _INDEX_EXTRA_MODULES:
        mod_path = code_root / rel_mod
        if mod_path.is_symlink():
            raise ValueError(f"refusing symbolic link: {mod_path}")
        if mod_path.is_file():
            raw = mod_path.read_bytes()
            h.update(b"\0mod\0" + rel_mod.encode("utf-8") + b"\0" + str(len(raw)).encode("ascii") + b"\0")
            h.update(raw)
    return h.hexdigest()


def _dataset_anchor_tokens(dataset_id: str) -> list[str]:
    if dataset_id.isascii():
        tokens = [m.group(0).lower() for m in _DATASET_WORD_RE.finditer(dataset_id)]
        if tokens:
            # Longest token minimizes false-positive candidate rows; any text match must contain all tokens.
            return [max(tokens, key=len)]
    return ["*"]


def _row_link_and_edge_keys(
    row: dict[str, Any],
    reg: Registry,
    association: set[str],
) -> tuple[str, str, int]:
    family, _, signature, comparison, conditions = json.loads(row["claim_key"])
    subj_p = json.loads(row["subject_json"])
    obj_p = json.loads(row["object_json"])
    subj_thing = claim_node(reg, subj_p, row["paper_id"], resolve_concept_labels=True)
    obj_thing = claim_node(reg, obj_p, row["paper_id"], resolve_concept_labels=True)
    sa = {"node_id": subj_thing["id"], "end_key": claim_end(subj_p, subj_thing["id"], reg=reg)}
    oa = {"node_id": obj_thing["id"], "end_key": claim_end(obj_p, obj_thing["id"], reg=reg)}
    link_key, nids = claim_link_key(
        family,
        sa,
        oa,
        signature,
        comparison,
        conditions,
        association_preds=association,
    )
    s_id, t_id = nids
    edge_tuple = (min(s_id, t_id), family, max(s_id, t_id)) if family in association else (s_id, family, t_id)
    edge_id = json.dumps(list(edge_tuple), separators=(",", ":"))
    is_oq = 1 if row.get("claim_type") == "open_question" else 0
    return link_key, edge_id, is_oq


def _git_output(repo_root: Path, *args: str, timeout: float = 30.0) -> bytes | None:
    env = dict(os.environ)
    env["GIT_NO_LAZY_FETCH"] = "1"
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            check=False,
            env=env,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _git_dir_tree_sha(repo_root: Path, subdir: str) -> str | None:
    out = _git_output(repo_root, "rev-parse", "--verify", "-q", f"HEAD:{subdir}")
    if out is None:
        return None
    sha = out.decode("ascii", errors="replace").strip()
    return sha if sha else None


def _git_papers_tree_sha(repo_root: Path) -> str | None:
    return _git_dir_tree_sha(repo_root, "papers")


def _git_dirty_rel_paths(repo_root: Path, subdir: str) -> list[str] | None:
    out = _git_output(repo_root, "status", "--porcelain", "-z", "--untracked-files=all", "--", subdir)
    if out is None:
        return None
    dirty: list[str] = []
    items = out.split(b"\x00")
    i = 0
    while i < len(items):
        rec = items[i]
        i += 1
        if len(rec) < 4:
            continue
        status_xy = rec[:2]
        rel_path = os.fsdecode(rec[3:])
        dirty.append(rel_path)
        if status_xy[0:1] in (b"R", b"C") and i < len(items):
            dirty.append(os.fsdecode(items[i]))
            i += 1
    return dirty


def _git_verif_file_shas(repo_root: Path) -> dict[str, str] | None:
    """Map `paper_id` -> git blob SHA for `trusted_verifications/<paper_id>.claims.json` under HEAD."""
    if _git_dir_tree_sha(repo_root, "trusted_verifications") is None:
        return {}
    out = _git_output(repo_root, "ls-tree", "-r", "-z", "HEAD", "--", "trusted_verifications")
    if out is None:
        return None
    by_pid: dict[str, str] = {}
    for rec in out.split(b"\x00"):
        if not rec:
            continue
        tab = rec.find(b"\t")
        if tab < 0:
            continue
        meta = rec[:tab].decode("ascii", errors="replace").split()
        if len(meta) < 3 or meta[1] != "blob":
            continue
        rel_path = os.fsdecode(rec[tab + 1 :])
        if rel_path.startswith("trusted_verifications/") and rel_path.endswith(".claims.json"):
            fname = rel_path[len("trusted_verifications/") :]
            if "/" not in fname:
                by_pid[fname[: -len(".claims.json")]] = meta[2]
    return by_pid


def _fs_verif_shas(vdir: Path | None) -> dict[str, str]:
    if vdir is None:
        return {}
    if vdir.is_symlink():
        raise ValueError(f"verifications_dir must not be a symbolic link: {vdir}")
    if not vdir.is_dir():
        return {}
    by_pid: dict[str, str] = {}
    for entry in os.scandir(vdir):
        if not entry.name.endswith(".claims.json"):
            continue
        pid = entry.name[: -len(".claims.json")]
        if entry.is_symlink():
            by_pid[pid] = "sym"
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        by_pid[pid] = f"1:{st.st_mtime_ns}:{st.st_size}"
    return by_pid


def _match_datasets_in_texts(
    texts_by_rel_dir: dict[str, str],
    named_datasets: set[str],
) -> dict[str, list[str]]:
    """Match `named_datasets` across arbitrary entry JSON texts identically to `compiler.dataset_ids_seen`."""
    if not named_datasets or not texts_by_rel_dir:
        return {rel: [] for rel in texts_by_rel_dir}

    simple_by_token: dict[str, list[str]] = {}
    compounds: list[tuple[str, list[str], re.Pattern[str]]] = []
    compound_tok_freq: dict[str, int] = {}
    always_check: list[tuple[str, re.Pattern[str]]] = []

    for d in named_datasets:
        if d.isascii():
            tokens = [m.group(0).lower() for m in _DATASET_WORD_RE.finditer(d)]
            if len(tokens) == 1 and len(tokens[0]) == len(d):
                simple_by_token.setdefault(tokens[0], []).append(d)
                continue
            if tokens:
                compounds.append((d, tokens, _dataset_id_pattern(d)))
                for tok in set(tokens):
                    compound_tok_freq[tok] = compound_tok_freq.get(tok, 0) + 1
                continue
        always_check.append((d, _dataset_id_pattern(d)))

    compound_by_anchor: dict[str, list[tuple[str, frozenset[str], re.Pattern[str]]]] = {}
    for d, tokens, pat in compounds:
        anchor = min(tokens, key=lambda t: (compound_tok_freq[t], -len(t)))
        compound_by_anchor.setdefault(anchor, []).append((d, frozenset(tokens), pat))

    legacy_patterns: list[tuple[str, re.Pattern[str]]] | None = None
    out: dict[str, list[str]] = {}
    for rel, text in texts_by_rel_dir.items():
        if not text.isascii() and any(ch in text for ch in _UNICODE_ASCII_FOLD_CHARS):
            if legacy_patterns is None:
                legacy_patterns = [(d, _dataset_id_pattern(d)) for d in named_datasets]
            out[rel] = sorted(d for d, pat in legacy_patterns if pat.search(text))
            continue
        text_tokens = {m.group(0).lower() for m in _DATASET_WORD_RE.finditer(text)}
        matched: list[str] = []
        for tok in text_tokens:
            if tok in simple_by_token:
                matched.extend(simple_by_token[tok])
            if tok in compound_by_anchor:
                for d, req_tokens, pat in compound_by_anchor[tok]:
                    if req_tokens <= text_tokens and pat.search(text):
                        matched.append(d)
        for d, pat in always_check:
            if pat.search(text):
                matched.append(d)
        out[rel] = sorted(matched)
    return out


def _git_dirty_paper_dirs(repo_root: Path, exclude_rel_dir: str | None = None) -> set[str] | None:
    """Return relative paper folders dirty/untracked under papers/, or None if git status fails."""
    out = _git_output(repo_root, "status", "--porcelain", "-z", "--untracked-files=all", "--", "papers")
    if out is None:
        return None
    dirty: set[str] = set()
    items = out.split(b"\x00")
    i = 0
    while i < len(items):
        rec = items[i]
        i += 1
        if len(rec) < 4:
            continue
        status_xy = rec[:2]
        path_bytes = rec[3:]
        rel_path = os.fsdecode(path_bytes)
        if status_xy[0:1] in (b"R", b"C") and i < len(items):
            # Rename/copy emits old path next in -z mode; check both.
            orig_path = os.fsdecode(items[i])
            i += 1
            for cand in (rel_path, orig_path):
                parts = cand.split("/")
                if len(parts) >= 3 and parts[0] == "papers":
                    folder = "/".join(parts[:3])
                    if folder != exclude_rel_dir:
                        dirty.add(folder)
            continue
        parts = rel_path.split("/")
        if len(parts) >= 3 and parts[0] == "papers":
            folder = "/".join(parts[:3])
            if folder != exclude_rel_dir:
                dirty.add(folder)
        elif rel_path == "papers" or rel_path.startswith("papers/"):
            dirty.add(rel_path)
    return dirty


def _git_paper_folder_shas(repo_root: Path) -> dict[str, str] | None:
    """Map `papers/<shard>/<PMCID>` -> deterministic SHA-256 of git blob SHAs under HEAD:papers."""
    out = _git_output(repo_root, "ls-tree", "-r", "-z", "HEAD", "--", "papers")
    if out is None:
        return None
    by_folder: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)
    for rec in out.split(b"\x00"):
        if not rec:
            continue
        tab = rec.find(b"\t")
        if tab < 0:
            continue
        meta = rec[:tab].decode("ascii", errors="replace").split()
        if len(meta) < 3 or meta[1] != "blob":
            continue
        blob_sha = meta[2]
        rel_path = os.fsdecode(rec[tab + 1 :])
        parts = rel_path.split("/")
        if len(parts) >= 4 and parts[0] == "papers":
            folder = "/".join(parts[:3])
            sub = "/".join(parts[3:])
            by_folder[folder].append((sub, blob_sha))
    out_shas: dict[str, str] = {}
    for folder, pairs in by_folder.items():
        pairs.sort()
        h = hashlib.sha256()
        for sub, bsha in pairs:
            h.update(sub.encode("utf-8", errors="surrogateescape") + b"\0" + bsha.encode("ascii") + b"\0")
        out_shas[folder] = h.hexdigest()
    return out_shas


def _hash_fs_stat(h: Any, label: bytes, fpath: Path) -> None:
    if fpath.is_symlink():
        h.update(b"sym\0" + label + b"\0")
        return
    try:
        st = fpath.stat()
    except OSError:
        h.update(b"0\0" + label + b"\0")
        return
    h.update(
        b"1\0"
        + label
        + b"\0"
        + str(st.st_mtime_ns).encode("ascii")
        + b"\0"
        + str(st.st_size).encode("ascii")
        + b"\0"
    )


def _fs_folder_fingerprint(entry_dir: Path) -> str:
    h = hashlib.sha256()
    for fname in _ENTRY_FINGERPRINT_FILES:
        _hash_fs_stat(h, fname.encode("ascii"), entry_dir / fname)
    for subdir in _ENTRY_FINGERPRINT_SUBDIRS:
        sdir = entry_dir / subdir
        if sdir.is_symlink():
            h.update(b"symdir\0" + subdir.encode("ascii") + b"\0")
            continue
        if not sdir.is_dir():
            h.update(b"nodir\0" + subdir.encode("ascii") + b"\0")
            continue
        h.update(b"dir\0" + subdir.encode("ascii") + b"\0")
        for child in sorted(sdir.iterdir(), key=lambda p: p.name):
            _hash_fs_stat(h, f"{subdir}/{child.name}".encode("utf-8", errors="surrogateescape"), child)
    return h.hexdigest()


def _scan_fs_entry_dirs(papers_root: Path) -> dict[str, Path]:
    if not papers_root.is_dir():
        return {}
    found: dict[str, Path] = {}
    for fname in ("paper.yaml", "experiments.yaml", "claims.yaml"):
        for p in papers_root.rglob(fname):
            pdir = p.parent
            try:
                rel = f"papers/{pdir.relative_to(papers_root).as_posix()}"
            except ValueError:
                continue
            found.setdefault(rel, pdir)
    return found


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE paper_folders (
            rel_dir TEXT PRIMARY KEY,
            tree_sha TEXT NOT NULL,
            paper_id TEXT NOT NULL,
            folder_name TEXT NOT NULL,
            pmcid TEXT,
            pmid TEXT,
            doi_norm TEXT,
            status TEXT NOT NULL,
            contributor TEXT,
            contributor_slug TEXT,
            year INTEGER,
            retracted INTEGER NOT NULL,
            schema_version TEXT,
            access_status TEXT,
            license TEXT,
            dataset_ids_json TEXT NOT NULL,
            excluded_reason TEXT,
            verif_sha TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX idx_pf_paper_id ON paper_folders(paper_id);
        CREATE INDEX idx_pf_pmcid ON paper_folders(pmcid);
        CREATE INDEX idx_pf_pmid ON paper_folders(pmid);
        CREATE INDEX idx_pf_doi ON paper_folders(doi_norm);
        CREATE INDEX idx_pf_slug ON paper_folders(contributor_slug);
        CREATE TABLE paper_claims (
            claim_id TEXT NOT NULL,
            rel_dir TEXT NOT NULL,
            paper_id TEXT NOT NULL,
            PRIMARY KEY (claim_id, rel_dir)
        );
        CREATE INDEX idx_pc_claim_id ON paper_claims(claim_id);
        CREATE INDEX idx_pc_rel_dir ON paper_claims(rel_dir);
        CREATE TABLE dataset_tokens (
            token TEXT NOT NULL,
            dataset_id TEXT NOT NULL,
            rel_dir TEXT NOT NULL,
            PRIMARY KEY (token, dataset_id, rel_dir)
        );
        CREATE INDEX idx_dt_rel_dir ON dataset_tokens(rel_dir);
        CREATE TABLE paper_claim_rows (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rel_dir TEXT NOT NULL,
            paper_id TEXT NOT NULL,
            link_key TEXT NOT NULL,
            edge_id TEXT NOT NULL,
            is_open_question INTEGER NOT NULL,
            row_json TEXT NOT NULL
        );
        CREATE INDEX idx_pcr_rel_dir ON paper_claim_rows(rel_dir);
        CREATE INDEX idx_pcr_link_key ON paper_claim_rows(link_key);
        CREATE INDEX idx_pcr_edge_oq ON paper_claim_rows(edge_id, is_open_question);
        CREATE TABLE paper_entry_text (
            rel_dir TEXT PRIMARY KEY,
            entry_text_zlib BLOB NOT NULL
        );
        """
    )


def _entry_has_reviews_or_confirmations(entry_dir: Path) -> tuple[bool, bool]:
    rev_dir = entry_dir / "reviews"
    conf_dir = entry_dir / "confirmations"
    has_reviews = rev_dir.is_symlink() or (rev_dir.is_dir() and any(rev_dir.glob("*.yaml")))
    has_confirmations = conf_dir.is_symlink() or (conf_dir.is_dir() and any(conf_dir.iterdir()))
    return has_reviews, has_confirmations


def _precompute_batch_verdicts(
    papers_root: Path,
    target_dirs: list[Path],
) -> tuple[
    dict[str, dict[str, list[dict[str, Any]]]],
    dict[str, dict[str, list[dict[str, Any]]]],
    dict[Path, Any],
    set[Path],
]:
    """Compute review and confirmation verdicts once across all reviewed/confirmed entries in a batch."""
    reviewed_dirs: set[Path] = set()
    confirmed_dirs: set[Path] = set()
    for entry_dir in target_dirs:
        has_rev, has_conf = _entry_has_reviews_or_confirmations(entry_dir)
        if has_rev:
            reviewed_dirs.add(entry_dir.resolve())
        if has_conf:
            confirmed_dirs.add(entry_dir.resolve())
    history_cache: dict[Path, Any] = {}
    verdicts_by_paper: dict[str, dict[str, list[dict[str, Any]]]] = {}
    confirmations_by_paper: dict[str, dict[str, list[dict[str, Any]]]] = {}
    if reviewed_dirs:
        verdicts_by_paper = paper_claim_verdicts(
            papers_root,
            only_dirs=reviewed_dirs,
            invalid_reviews=[],
            history_cache=history_cache,
        )
    if confirmed_dirs:
        confirmations_by_paper = paper_confirmation_verdicts(
            papers_root,
            only_dirs=confirmed_dirs,
            invalid_confirmations=[],
        )
    return verdicts_by_paper, confirmations_by_paper, history_cache, (reviewed_dirs | confirmed_dirs)


_WORKER_STATE: dict[str, Any] = {}


def _worker_init(repo_root_str: str, vdir_str: str | None) -> None:
    repo_root = Path(repo_root_str)
    reg = Registry.load(repo_root)
    _WORKER_STATE["repo_root"] = repo_root
    _WORKER_STATE["reg"] = reg
    _WORKER_STATE["vdir"] = Path(vdir_str) if vdir_str is not None else None
    _WORKER_STATE["association"] = set(fixed_list("association_predicates"))


def _worker_index_batch(batch: list[tuple[str, str, str, str]]) -> list[dict[str, Any]]:
    repo_root: Path = _WORKER_STATE["repo_root"]
    reg: Registry = _WORKER_STATE["reg"]
    vdir: Path | None = _WORKER_STATE["vdir"]
    association: set[str] = _WORKER_STATE["association"]
    out: list[dict[str, Any]] = []
    for entry_dir_str, rel_dir, tree_sha, vsha in batch:
        verif_map = {Path(entry_dir_str).name: vsha} if vsha else {}
        item = _REAL_INDEX_SINGLE_ENTRY(
            Path(entry_dir_str),
            rel_dir,
            tree_sha,
            reg,
            repo_root,
            vdir,
            association,
            verif_shas=verif_map,
        )
        # Ensure paper_id lookup uses the exact precomputed verif_sha even when paper_id != folder name.
        if vsha:
            folder_list = list(item["folder"])
            folder_list[17] = vsha
            item["folder"] = tuple(folder_list)
        out.append(item)
    return out


_INSERT_CHUNK_SIZE = 250
_WORKER_BATCH_SIZE = 40


def _iter_indexed_chunks(
    items: list[tuple[Path, str, str]],
    reg: Registry,
    repo_root: Path,
    vdir: Path | None,
    association: set[str],
    *,
    verif_shas: dict[str, str] | None,
    papers_root: Path,
    workers: int,
) -> Any:
    """Yield chunks of indexed entry dicts, batching review/confirmation verdicts once and optionally using processes."""
    if not items:
        return
    use_batch = _index_single_entry is _REAL_INDEX_SINGLE_ENTRY
    if not use_batch:
        buf: list[dict[str, Any]] = []
        for entry_dir, rel_dir, tree_sha in items:
            buf.append(
                _index_single_entry(
                    entry_dir,
                    rel_dir,
                    tree_sha,
                    reg,
                    repo_root,
                    vdir,
                    association,
                    verif_shas=verif_shas,
                )
            )
            if len(buf) >= _INSERT_CHUNK_SIZE:
                yield buf
                buf = []
        if buf:
            yield buf
        return

    verdicts_by_paper, confirmations_by_paper, history_cache, special_dirs = _precompute_batch_verdicts(
        papers_root,
        [entry_dir for entry_dir, _rel, _sha in items],
    )
    plain_items: list[tuple[Path, str, str]] = []
    special_items: list[tuple[Path, str, str]] = []
    for entry in items:
        if entry[0].resolve() in special_dirs:
            special_items.append(entry)
        else:
            plain_items.append(entry)

    buf = []
    for entry_dir, rel_dir, tree_sha in special_items:
        buf.append(
            _index_single_entry(
                entry_dir,
                rel_dir,
                tree_sha,
                reg,
                repo_root,
                vdir,
                association,
                verif_shas=verif_shas,
                verdicts_by_paper=verdicts_by_paper,
                confirmations_by_paper=confirmations_by_paper,
                history_cache=history_cache,
            )
        )
        if len(buf) >= _INSERT_CHUNK_SIZE:
            yield buf
            buf = []

    if workers > 1 and len(plain_items) >= 2:
        worker_batches: list[list[tuple[str, str, str, str]]] = []
        cur: list[tuple[str, str, str, str]] = []
        for entry_dir, rel_dir, tree_sha in plain_items:
            vsha = verif_shas.get(entry_dir.name, "") if verif_shas is not None else ""
            cur.append((str(entry_dir), rel_dir, tree_sha, vsha))
            if len(cur) >= _WORKER_BATCH_SIZE:
                worker_batches.append(cur)
                cur = []
        if cur:
            worker_batches.append(cur)
        n_workers = min(workers, len(worker_batches))
        vdir_str = str(vdir) if vdir is not None else None
        with concurrent.futures.ProcessPoolExecutor(
            max_workers=n_workers,
            initializer=_worker_init,
            initargs=(str(repo_root), vdir_str),
        ) as ex:
            for batch_out in ex.map(_worker_index_batch, worker_batches):
                if verif_shas:
                    for item in batch_out:
                        pid = str(item["folder"][2])
                        vsha = verif_shas.get(pid, "")
                        if vsha != item["folder"][17]:
                            folder_list = list(item["folder"])
                            folder_list[17] = vsha
                            item["folder"] = tuple(folder_list)
                buf.extend(batch_out)
                if len(buf) >= _INSERT_CHUNK_SIZE:
                    yield buf
                    buf = []
    else:
        for entry_dir, rel_dir, tree_sha in plain_items:
            buf.append(
                _index_single_entry(
                    entry_dir,
                    rel_dir,
                    tree_sha,
                    reg,
                    repo_root,
                    vdir,
                    association,
                    verif_shas=verif_shas,
                    verdicts_by_paper=verdicts_by_paper,
                    confirmations_by_paper=confirmations_by_paper,
                    history_cache=history_cache,
                )
            )
            if len(buf) >= _INSERT_CHUNK_SIZE:
                yield buf
                buf = []
    if buf:
        yield buf


def _index_single_entry(
    entry_dir: Path,
    rel_dir: str,
    tree_sha: str,
    reg: Registry,
    repo_root: Path,
    vdir: Path | None,
    association: set[str],
    *,
    verif_shas: dict[str, str] | None = None,
    verdicts_by_paper: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
    confirmations_by_paper: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
    history_cache: dict[Path, Any] | None = None,
) -> dict[str, Any]:
    """Read and extract index rows for one paper entry directory."""
    paper_yaml = entry_dir / "paper.yaml"
    paper_doc: Any = _UNSET
    if not paper_yaml.is_symlink() and paper_yaml.is_file():
        try:
            paper_doc = safe_yaml_load(paper_yaml.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError, Exception):
            paper_doc = _UNSET

    fallback_id = entry_dir.name
    paper_id = (
        paper_doc["paper_id"].strip()
        if isinstance(paper_doc, dict) and isinstance(paper_doc.get("paper_id"), str) and paper_doc["paper_id"].strip()
        else fallback_id
    )
    pmcid = _as_str_id(paper_doc.get("pmcid")) if isinstance(paper_doc, dict) else None
    pmid = _as_str_id(paper_doc.get("pmid")) if isinstance(paper_doc, dict) else None
    doi_norm = _norm_doi(paper_doc.get("doi")) if isinstance(paper_doc, dict) else None

    try:
        if paper_yaml.is_symlink():
            raise ValueError(f"{paper_yaml} is a symbolic link, not a regular file")
        if not paper_yaml.is_file():
            raise FileNotFoundError(f"{paper_yaml} is missing")
        version = entry_version(entry_dir, paper_doc=paper_doc)
        if version not in CURRENT_VERSIONS:
            raise ValueError(f"{entry_dir}: unsupported schema_version {version!r}")
        for name in V02_ENTRY_FILES:
            fpath = entry_dir / f"{name}.yaml"
            if fpath.is_symlink():
                raise ValueError(f"{fpath} is a symbolic link, not a regular file")
        read_doc = read_entry(entry_dir, reg, repo_root, paper_doc=paper_doc, skip_validation=False)
        p_doc = read_doc["paper"]
        contrib = _entry_contributor_key({"dir": rel_dir, "paper_id": read_doc["paper_id"], "paper": p_doc})
        contrib_slug = _contributor_slug(contrib) if contrib else None
        qids: list[str] = [c["claim_id"] for c in read_doc["claims"]] + [
            c["claim_id"] for c in read_doc.get("method_performance_claims") or []
        ]
        named_ds = sorted({
            d["dataset_id"]
            for x in read_doc["experiments"]
            for d in x.get("datasets") or []
            if d.get("dataset_id")
        })
        claims_raw: bytes | None = None
        cpath = entry_dir / "claims.yaml"
        if cpath.is_file() and not cpath.is_symlink():
            claims_raw = cpath.read_bytes()
        acc_status = p_doc.get("access_status") if isinstance(p_doc.get("access_status"), str) else ""
        has_reviews, has_confirmations = _entry_has_reviews_or_confirmations(entry_dir)
        if has_reviews or has_confirmations:
            papers_root_for_reviews = (
                repo_root / "papers"
                if entry_dir.resolve().parent.parent == (repo_root / "papers").resolve()
                else entry_dir.parent.parent
            )
            claim_statuses = resolve_papers_verification_statuses(
                papers_root_for_reviews,
                [read_doc],
                verifications_dir=vdir,
                repo_root=repo_root,
                only_dirs={entry_dir.resolve()},
                history_cache=history_cache,
                verdicts_by_paper=verdicts_by_paper,
                confirmations_by_paper=confirmations_by_paper,
                access_statuses={read_doc["paper_id"]: acc_status},
            )
        else:
            machine_set = (
                read_machine_verifications(read_doc["paper_id"], vdir, claims_raw=claims_raw, access_status=acc_status)
                if vdir is not None
                else set()
            )
            claim_statuses = {
                qid: ("machine_verified" if qid in machine_set else DEFAULT_VERIFICATION_STATUS)
                for qid in qids
            }
        # Store enriched claims_map rows using this paper's own datasets in entry_dataset_ids; incremental query
        # enriches partner entry_dataset_ids from paper_entry_text when overlapping links exist.
        raw_rows = _entry_claims_map_rows(read_doc, named_ds, claim_statuses=claim_statuses)
        entry_text = json.dumps(
            [read_doc["models"], read_doc["contexts"], read_doc["experiments"], [c["stored"] for c in read_doc["claims"]]],
            ensure_ascii=False,
        )
        entry_text_zlib = zlib.compress(entry_text.encode("utf-8"), level=1)
        is_ret = p_doc.get("retracted") is True
        claim_rows: list[tuple[str, str, int, str]] = []
        for r in raw_rows:
            lkey, eid, is_oq = _row_link_and_edge_keys(r, reg, association)
            claim_rows.append((lkey, eid, is_oq, json.dumps(r, ensure_ascii=False, separators=(",", ":"))))
        vsha = verif_shas.get(read_doc["paper_id"], "") if verif_shas is not None else ""
        return {
            "folder": (
                rel_dir,
                tree_sha,
                read_doc["paper_id"],
                entry_dir.name,
                _as_str_id(p_doc.get("pmcid")),
                _as_str_id(p_doc.get("pmid")),
                _norm_doi(p_doc.get("doi")),
                "v02",
                contrib,
                contrib_slug,
                p_doc.get("year") if isinstance(p_doc.get("year"), int) else None,
                1 if is_ret else 0,
                str(read_doc.get("stored_schema_version") or p_doc.get("schema_version") or ""),
                acc_status,
                p_doc.get("license") if isinstance(p_doc.get("license"), str) else None,
                json.dumps(named_ds, ensure_ascii=False),
                None,
                vsha,
            ),
            "claims": [(qid, rel_dir, read_doc["paper_id"]) for qid in qids],
            "dataset_tokens": [
                (tok, ds, rel_dir) for ds in named_ds for tok in _dataset_anchor_tokens(ds)
            ],
            "claim_rows": claim_rows,
            "entry_text_zlib": entry_text_zlib,
        }
    except Exception as exc:
        vsha = verif_shas.get(paper_id, "") if verif_shas is not None else ""
        return {
            "folder": (
                rel_dir,
                tree_sha,
                paper_id,
                entry_dir.name,
                pmcid,
                pmid,
                doi_norm,
                "excluded",
                None,
                None,
                None,
                0,
                None,
                None,
                None,
                "[]",
                str(exc) or type(exc).__name__,
                vsha,
            ),
            "claims": [],
            "dataset_tokens": [],
            "claim_rows": [],
            "entry_text_zlib": None,
        }


def _delete_rel_dirs(conn: sqlite3.Connection, rel_dirs: list[str]) -> None:
    if not rel_dirs:
        return
    for i in range(0, len(rel_dirs), _SQL_CHUNK):
        chunk = rel_dirs[i : i + _SQL_CHUNK]
        placeholders = ",".join("?" for _ in chunk)
        conn.execute(f"DELETE FROM paper_entry_text WHERE rel_dir IN ({placeholders})", chunk)
        conn.execute(f"DELETE FROM paper_claim_rows WHERE rel_dir IN ({placeholders})", chunk)
        conn.execute(f"DELETE FROM dataset_tokens WHERE rel_dir IN ({placeholders})", chunk)
        conn.execute(f"DELETE FROM paper_claims WHERE rel_dir IN ({placeholders})", chunk)
        conn.execute(f"DELETE FROM paper_folders WHERE rel_dir IN ({placeholders})", chunk)


def _insert_indexed_entries(conn: sqlite3.Connection, indexed: list[dict[str, Any]]) -> None:
    if not indexed:
        return
    folder_rows = [item["folder"] for item in indexed]
    claim_rows = [row for item in indexed for row in item["claims"]]
    token_rows = [row for item in indexed for row in item["dataset_tokens"]]
    pcr_rows = [
        (item["folder"][0], item["folder"][2], lkey, eid, is_oq, rjson)
        for item in indexed
        for lkey, eid, is_oq, rjson in item["claim_rows"]
    ]
    text_rows = [
        (item["folder"][0], item["entry_text_zlib"])
        for item in indexed
        if item.get("entry_text_zlib") is not None
    ]
    conn.executemany(
        """
        INSERT INTO paper_folders (
            rel_dir, tree_sha, paper_id, folder_name, pmcid, pmid, doi_norm, status,
            contributor, contributor_slug, year, retracted, schema_version,
            access_status, license, dataset_ids_json, excluded_reason, verif_sha
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        folder_rows,
    )
    if claim_rows:
        conn.executemany(
            "INSERT INTO paper_claims (claim_id, rel_dir, paper_id) VALUES (?,?,?)",
            claim_rows,
        )
    if token_rows:
        conn.executemany(
            "INSERT OR IGNORE INTO dataset_tokens (token, dataset_id, rel_dir) VALUES (?,?,?)",
            token_rows,
        )
    if pcr_rows:
        conn.executemany(
            """
            INSERT INTO paper_claim_rows (rel_dir, paper_id, link_key, edge_id, is_open_question, row_json)
            VALUES (?,?,?,?,?,?)
            """,
            pcr_rows,
        )
    if text_rows:
        conn.executemany(
            "INSERT INTO paper_entry_text (rel_dir, entry_text_zlib) VALUES (?,?)",
            text_rows,
        )


_REAL_INDEX_SINGLE_ENTRY = _index_single_entry


class CorpusIndex:
    """Query handle for the pre-computed SQLite corpus index of merged papers."""

    def __init__(self, conn: sqlite3.Connection | None, index_path: Path | None = None) -> None:
        self._conn = conn
        self.index_path = index_path

    @property
    def is_empty(self) -> bool:
        return self._conn is None

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "CorpusIndex":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    @classmethod
    def open_or_build(
        cls,
        repo_root: Path,
        reg: Registry,
        *,
        index_path: Path | None = None,
        exclude_rel_dir: str | None = None,
        backup_dir: Path | None = None,
        allow_create: bool = True,
        workers: int = 1,
    ) -> "CorpusIndex":
        """Open an up-to-date corpus index or build/update it incrementally from `repo_root / 'papers'`."""
        papers_root = repo_root / "papers"
        if not papers_root.is_dir():
            return cls(None)

        if not hasattr(reg, "get"):
            return cls(None)

        target_path = index_path if index_path is not None else default_corpus_index_path(repo_root)
        _check_no_symlinks_to(target_path)
        env_digest = corpus_index_env_digest(repo_root, reg)
        vdir = resolve_verifications_dir(papers_root, repo_root=repo_root)
        association = set(fixed_list("association_predicates"))

        is_git_repo = (repo_root / ".git").exists()
        head_papers_tree = _git_papers_tree_sha(repo_root) if is_git_repo else None
        head_verif_tree = (_git_dir_tree_sha(repo_root, "trusted_verifications") or "") if head_papers_tree is not None else ""
        dirty_dirs: set[str] | None = None
        verif_dirty: list[str] | None = None
        if head_papers_tree is not None:
            dirty_dirs = _git_dirty_paper_dirs(repo_root, exclude_rel_dir=exclude_rel_dir)
            verif_dirty = _git_dirty_rel_paths(repo_root, "trusted_verifications")

        default_vdir = (repo_root / "trusted_verifications").resolve()
        vdir_is_repo = vdir is not None and vdir.resolve() == default_vdir
        use_git_fast = (
            head_papers_tree is not None
            and dirty_dirs is not None
            and len(dirty_dirs) == 0
            and vdir_is_repo
            and verif_dirty is not None
            and len(verif_dirty) == 0
        )

        existing_conn: sqlite3.Connection | None = None
        existing_meta: dict[str, str] = {}
        if target_path.is_file():
            try:
                existing_conn = sqlite3.connect(str(target_path))
                rows = existing_conn.execute("SELECT key, value FROM meta").fetchall()
                existing_meta = {str(k): str(v) for k, v in rows}
                if (
                    existing_meta.get("version") != CORPUS_INDEX_VERSION
                    or existing_meta.get("env_digest") != env_digest
                ):
                    existing_conn.close()
                    existing_conn = None
                    existing_meta = {}
            except (sqlite3.DatabaseError, OSError):
                if existing_conn is not None:
                    existing_conn.close()
                existing_conn = None
                existing_meta = {}

        if existing_conn is not None:
            if (
                use_git_fast
                and existing_meta.get("mode") == "git"
                and existing_meta.get("papers_tree_sha") == head_papers_tree
                and existing_meta.get("verif_tree_sha", "") == head_verif_tree
            ):
                return cls(existing_conn, target_path)

            if use_git_fast and existing_meta.get("mode") == "git":
                old_rows = {
                    str(r[0]): (str(r[1]), str(r[2]), str(r[3]))
                    for r in existing_conn.execute(
                        "SELECT rel_dir, tree_sha, paper_id, verif_sha FROM paper_folders"
                    ).fetchall()
                }
                if existing_meta.get("papers_tree_sha") != head_papers_tree:
                    folder_shas = _git_paper_folder_shas(repo_root)
                else:
                    folder_shas = {rel: row[0] for rel, row in old_rows.items()}
                if existing_meta.get("verif_tree_sha", "") != head_verif_tree:
                    verif_shas = _git_verif_file_shas(repo_root)
                else:
                    verif_shas = None
                if folder_shas is not None and (verif_shas is not None or existing_meta.get("verif_tree_sha", "") == head_verif_tree):
                    removed = sorted(set(old_rows) - set(folder_shas))
                    changed: list[str] = []
                    for rel, sha in sorted(folder_shas.items()):
                        old = old_rows.get(rel)
                        if old is None or old[0] != sha:
                            changed.append(rel)
                        elif verif_shas is not None and old[2] != verif_shas.get(old[1], ""):
                            changed.append(rel)
                    if removed or changed:
                        if verif_shas is None:
                            verif_shas = _git_verif_file_shas(repo_root) or {}
                        work_items: list[tuple[Path, str, str]] = []
                        for rel in changed:
                            entry_dir = (
                                backup_dir
                                if (rel == exclude_rel_dir and backup_dir is not None and backup_dir.exists())
                                else (repo_root / rel)
                            )
                            if entry_dir.is_dir():
                                work_items.append((entry_dir, rel, folder_shas[rel]))
                        with existing_conn:
                            _delete_rel_dirs(existing_conn, removed + changed)
                        for chunk in _iter_indexed_chunks(
                            work_items,
                            reg,
                            repo_root,
                            vdir,
                            association,
                            verif_shas=verif_shas,
                            papers_root=papers_root,
                            workers=workers,
                        ):
                            with existing_conn:
                                _insert_indexed_entries(existing_conn, chunk)
                        with existing_conn:
                            existing_conn.execute(
                                "INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)",
                                ("papers_tree_sha", head_papers_tree),
                            )
                            existing_conn.execute(
                                "INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)",
                                ("verif_tree_sha", head_verif_tree),
                            )
                    else:
                        with existing_conn:
                            existing_conn.execute(
                                "INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)",
                                ("papers_tree_sha", head_papers_tree),
                            )
                            existing_conn.execute(
                                "INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)",
                                ("verif_tree_sha", head_verif_tree),
                            )
                    return cls(existing_conn, target_path)

        # Filesystem scan (either non-git repo, dirty working tree, or cold build).
        fs_dirs = _scan_fs_entry_dirs(papers_root)
        if exclude_rel_dir:
            if backup_dir is not None and backup_dir.exists():
                fs_dirs[exclude_rel_dir] = backup_dir
            else:
                fs_dirs.pop(exclude_rel_dir, None)

        if not fs_dirs and existing_conn is None:
            return cls(None)

        if use_git_fast:
            git_shas = _git_paper_folder_shas(repo_root) or {}
            folder_shas = {rel: git_shas.get(rel) or _fs_folder_fingerprint(pdir) for rel, pdir in fs_dirs.items()}
            verif_shas = _git_verif_file_shas(repo_root)
            if verif_shas is None:
                verif_shas = _fs_verif_shas(vdir)
            mode = "git"
        else:
            folder_shas = {rel: _fs_folder_fingerprint(pdir) for rel, pdir in fs_dirs.items()}
            verif_shas = _fs_verif_shas(vdir)
            mode = "fs"

        if existing_conn is not None:
            old_rows = {
                str(r[0]): (str(r[1]), str(r[2]), str(r[3]))
                for r in existing_conn.execute(
                    "SELECT rel_dir, tree_sha, paper_id, verif_sha FROM paper_folders"
                ).fetchall()
            }
            removed = sorted(set(old_rows) - set(folder_shas))
            changed = []
            for rel, sha in sorted(folder_shas.items()):
                old = old_rows.get(rel)
                if old is None or old[0] != sha or old[2] != verif_shas.get(old[1], ""):
                    changed.append(rel)
            if removed or changed or existing_meta.get("mode") != mode:
                work_items = [(fs_dirs[rel], rel, folder_shas[rel]) for rel in changed]
                with existing_conn:
                    _delete_rel_dirs(existing_conn, removed + changed)
                for chunk in _iter_indexed_chunks(
                    work_items,
                    reg,
                    repo_root,
                    vdir,
                    association,
                    verif_shas=verif_shas,
                    papers_root=papers_root,
                    workers=workers,
                ):
                    with existing_conn:
                        _insert_indexed_entries(existing_conn, chunk)
                with existing_conn:
                    existing_conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)", ("mode", mode)
                    )
                    existing_conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)",
                        ("papers_tree_sha", head_papers_tree or ""),
                    )
                    existing_conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)",
                        ("verif_tree_sha", head_verif_tree if mode == "git" else ""),
                    )
            return cls(existing_conn, target_path)

        if not allow_create:
            return cls(None)

        target_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".gate_corpus_", suffix=".sqlite.tmp", dir=target_path.parent)
        os.close(fd)
        tmp_db = Path(tmp_name)
        try:
            conn = sqlite3.connect(str(tmp_db))
            try:
                conn.execute("PRAGMA journal_mode = DELETE")
                conn.execute("PRAGMA synchronous = NORMAL")
                _create_schema(conn)
                work_items = [(fs_dirs[rel], rel, folder_shas[rel]) for rel in sorted(fs_dirs)]
                for chunk in _iter_indexed_chunks(
                    work_items,
                    reg,
                    repo_root,
                    vdir,
                    association,
                    verif_shas=verif_shas,
                    papers_root=papers_root,
                    workers=workers,
                ):
                    with conn:
                        _insert_indexed_entries(conn, chunk)
                with conn:
                    conn.executemany(
                        "INSERT INTO meta (key, value) VALUES (?,?)",
                        [
                            ("version", CORPUS_INDEX_VERSION),
                            ("env_digest", env_digest),
                            ("mode", mode),
                            ("papers_tree_sha", head_papers_tree or ""),
                            ("verif_tree_sha", head_verif_tree if mode == "git" else ""),
                        ],
                    )
            finally:
                conn.close()
            os.replace(tmp_db, target_path)
        except Exception:
            tmp_db.unlink(missing_ok=True)
            raise

        final_conn = sqlite3.connect(str(target_path))
        return cls(final_conn, target_path)

    @classmethod
    def open_if_fresh(
        cls,
        repo_root: Path,
        reg: Registry | None = None,
        *,
        index_path: Path | None = None,
        exclude_rel_dir: str | None = None,
    ) -> "CorpusIndex | None":
        """Open an existing index only if it is provably up-to-date with `HEAD:papers` and `HEAD:trusted_verifications`; else None."""
        papers_root = repo_root / "papers"
        if not papers_root.is_dir() or not (repo_root / ".git").exists():
            return None
        target_path = index_path if index_path is not None else default_corpus_index_path(repo_root)
        if not target_path.is_file() or target_path.is_symlink():
            return None
        head_papers_tree = _git_papers_tree_sha(repo_root)
        if head_papers_tree is None:
            return None
        head_verif_tree = _git_dir_tree_sha(repo_root, "trusted_verifications") or ""
        dirty = _git_dirty_paper_dirs(repo_root, exclude_rel_dir=exclude_rel_dir)
        if dirty is None or dirty:
            return None
        verif_dirty = _git_dirty_rel_paths(repo_root, "trusted_verifications")
        if verif_dirty is None or verif_dirty:
            return None
        try:
            conn = sqlite3.connect(f"file:{target_path}?mode=ro", uri=True)
            rows = conn.execute("SELECT key, value FROM meta").fetchall()
            meta = {str(k): str(v) for k, v in rows}
            if meta.get("version") != CORPUS_INDEX_VERSION or meta.get("mode") != "git":
                conn.close()
                return None
            if meta.get("papers_tree_sha") != head_papers_tree or meta.get("verif_tree_sha", "") != head_verif_tree:
                conn.close()
                return None
            if reg is not None and hasattr(reg, "get"):
                if meta.get("env_digest") != corpus_index_env_digest(repo_root, reg):
                    conn.close()
                    return None
        except (sqlite3.DatabaseError, OSError):
            return None
        return cls(conn, target_path)

    def find_duplicate_paper_ids(
        self, paper_ids: list[str], *, exclude_rel_dirs: set[str] | None = None
    ) -> list[str]:
        if self._conn is None or not paper_ids:
            return []
        excl = exclude_rel_dirs or set()
        dups: set[str] = set()
        for pid in set(paper_ids):
            rows = self._conn.execute(
                "SELECT rel_dir FROM paper_folders WHERE paper_id = ? AND status != 'excluded'",
                (pid,),
            ).fetchall()
            for (rel_dir,) in rows:
                if str(rel_dir) not in excl:
                    dups.add(pid)
        return sorted(dups)

    def find_duplicate_ids(
        self,
        pmcid: str,
        pmid: str | None,
        doi: str | None,
        *,
        exclude_folder: str | None = None,
    ) -> list[str]:
        if self._conn is None:
            return []
        problems: list[str] = []
        target_pmid = pmid.strip() if isinstance(pmid, str) and pmid.strip() else None
        target_doi = _norm_doi(doi)
        for rel_dir, in self._conn.execute(
            "SELECT rel_dir FROM paper_folders WHERE pmcid = ? OR paper_id = ? OR folder_name = ?",
            (pmcid, pmcid, pmcid),
        ).fetchall():
            rel = str(rel_dir)
            if exclude_folder and rel == exclude_folder:
                continue
            problems.append(f"duplicate pmcid {pmcid} already exists in {rel}")
        if target_pmid:
            for rel_dir, in self._conn.execute(
                "SELECT rel_dir FROM paper_folders WHERE pmid = ?",
                (target_pmid,),
            ).fetchall():
                rel = str(rel_dir)
                if exclude_folder and rel == exclude_folder:
                    continue
                problems.append(f"duplicate pmid {target_pmid} already exists in {rel}")
        if target_doi:
            for rel_dir, in self._conn.execute(
                "SELECT rel_dir FROM paper_folders WHERE doi_norm = ?",
                (target_doi,),
            ).fetchall():
                rel = str(rel_dir)
                if exclude_folder and rel == exclude_folder:
                    continue
                problems.append(f"duplicate doi {target_doi} already exists in {rel}")
        return sorted(set(problems))

    def find_duplicate_claim_ids(
        self, claim_ids: list[str], *, exclude_rel_dirs: set[str] | None = None
    ) -> list[str]:
        if self._conn is None or not claim_ids:
            return []
        excl = exclude_rel_dirs or set()
        dups: set[str] = set()
        unique_ids = sorted(set(claim_ids))
        for i in range(0, len(unique_ids), _SQL_CHUNK):
            chunk = unique_ids[i : i + _SQL_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT claim_id, rel_dir FROM paper_claims WHERE claim_id IN ({placeholders})",
                chunk,
            ).fetchall()
            for cid, rel_dir in rows:
                if str(rel_dir) not in excl:
                    dups.add(str(cid))
        return sorted(dups)

    def matching_dataset_ids(
        self,
        entry: dict[str, Any],
        own_dataset_ids: list[str],
        *,
        exclude_rel_dirs: set[str] | None = None,
    ) -> list[str]:
        """Exact `dataset_ids_seen` match for one entry against all corpus dataset IDs."""
        text = json.dumps(
            [entry["models"], entry["contexts"], entry["experiments"], [c["stored"] for c in entry["claims"]]],
            ensure_ascii=False,
        )
        candidates: set[str] = set(own_dataset_ids)
        if self._conn is not None:
            excl = exclude_rel_dirs or set()
            has_fold_chars = not text.isascii() and any(ch in text for ch in _UNICODE_ASCII_FOLD_CHARS)
            if has_fold_chars:
                rows = self._conn.execute(
                    "SELECT DISTINCT dataset_id, rel_dir FROM dataset_tokens"
                ).fetchall()
                for ds, rel_dir in rows:
                    if str(rel_dir) not in excl:
                        candidates.add(str(ds))
            else:
                tokens = sorted({m.group(0).lower() for m in _DATASET_WORD_RE.finditer(text)} | {"*"})
                for i in range(0, len(tokens), _SQL_CHUNK):
                    chunk = tokens[i : i + _SQL_CHUNK]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = self._conn.execute(
                        f"SELECT DISTINCT dataset_id, rel_dir FROM dataset_tokens WHERE token IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    for ds, rel_dir in rows:
                        if str(rel_dir) not in excl:
                            candidates.add(str(ds))
        return sorted(ds for ds in candidates if _dataset_id_pattern(ds).search(text))

    def fetch_overlapping_claim_rows(
        self,
        local_rows: list[dict[str, Any]],
        reg: Registry,
        *,
        exclude_rel_dirs: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Fetch existing corpus `normal_claim_rows` and `years` for links/edges touched by `local_rows`."""
        if self._conn is None or not local_rows:
            return [], {}
        association = set(fixed_list("association_predicates"))
        excl = exclude_rel_dirs or set()
        local_link_keys: set[str] = set()
        oq_edge_ids: set[str] = set()
        finding_edge_ids: set[str] = set()
        for r in local_rows:
            lkey, eid, is_oq = _row_link_and_edge_keys(r, reg, association)
            local_link_keys.add(lkey)
            if is_oq:
                oq_edge_ids.add(eid)
            elif not r.get("paper_retracted") and r.get("verification_status") != "disputed":
                finding_edge_ids.add(eid)

        extra_link_keys: set[str] = set()
        # Any open-question link in the corpus on an edge where local_rows adds a finding:
        if finding_edge_ids:
            fe_list = sorted(finding_edge_ids)
            for i in range(0, len(fe_list), _SQL_CHUNK):
                chunk = fe_list[i : i + _SQL_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                for lkey, rel_dir in self._conn.execute(
                    f"SELECT DISTINCT link_key, rel_dir FROM paper_claim_rows "
                    f"WHERE edge_id IN ({placeholders}) AND is_open_question = 1",
                    chunk,
                ).fetchall():
                    if str(rel_dir) not in excl:
                        extra_link_keys.add(str(lkey))

        all_link_keys = sorted(local_link_keys | extra_link_keys)
        fetched_by_id: dict[int, tuple[str, dict[str, Any]]] = {}
        for i in range(0, len(all_link_keys), _SQL_CHUNK):
            chunk = all_link_keys[i : i + _SQL_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            for row_id, rel_dir, row_json in self._conn.execute(
                f"SELECT id, rel_dir, row_json FROM paper_claim_rows WHERE link_key IN ({placeholders})",
                chunk,
            ).fetchall():
                if str(rel_dir) not in excl:
                    fetched_by_id[int(row_id)] = (str(rel_dir), json.loads(row_json))

        # Finding rows for any edge_id that has an open question (either local or fetched).
        all_oq_edge_ids = set(oq_edge_ids)
        for _, row_obj in fetched_by_id.values():
            if row_obj.get("claim_type") == "open_question":
                _, eid, _ = _row_link_and_edge_keys(row_obj, reg, association)
                all_oq_edge_ids.add(eid)
        if all_oq_edge_ids:
            oq_list = sorted(all_oq_edge_ids)
            for i in range(0, len(oq_list), _SQL_CHUNK):
                chunk = oq_list[i : i + _SQL_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                for row_id, rel_dir, row_json in self._conn.execute(
                    f"SELECT id, rel_dir, row_json FROM paper_claim_rows "
                    f"WHERE edge_id IN ({placeholders}) AND is_open_question = 0",
                    chunk,
                ).fetchall():
                    if str(rel_dir) not in excl and int(row_id) not in fetched_by_id:
                        fetched_by_id[int(row_id)] = (str(rel_dir), json.loads(row_json))

        partner_items = sorted(fetched_by_id.items())
        partner_rows = [row_obj for _, (_, row_obj) in partner_items]
        all_named_ds = {
            ds
            for r in (*local_rows, *partner_rows)
            for ds in json.loads(r.get("named_dataset_ids") or "[]")
            if ds
        }
        if partner_items and all_named_ds:
            partner_rel_dirs = sorted({rel_dir for _, (rel_dir, _) in partner_items})
            texts_by_rel_dir: dict[str, str] = {}
            for i in range(0, len(partner_rel_dirs), _SQL_CHUNK):
                chunk = partner_rel_dirs[i : i + _SQL_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                for rel_dir, blob in self._conn.execute(
                    f"SELECT rel_dir, entry_text_zlib FROM paper_entry_text WHERE rel_dir IN ({placeholders})",
                    chunk,
                ).fetchall():
                    if blob is not None:
                        texts_by_rel_dir[str(rel_dir)] = zlib.decompress(bytes(blob)).decode("utf-8")
            matched_by_rel = _match_datasets_in_texts(texts_by_rel_dir, all_named_ds)
            for _, (rel_dir, row_obj) in partner_items:
                extra = matched_by_rel.get(rel_dir)
                if extra:
                    existing = set(json.loads(row_obj.get("entry_dataset_ids") or "[]"))
                    merged = sorted(existing | set(extra))
                    if len(merged) != len(existing):
                        row_obj["entry_dataset_ids"] = json.dumps(merged)

        partner_pids = sorted({str(r["paper_id"]) for r in partner_rows})
        partner_years: dict[str, Any] = {}
        for i in range(0, len(partner_pids), _SQL_CHUNK):
            chunk = partner_pids[i : i + _SQL_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            for pid, yr, rel_dir in self._conn.execute(
                f"SELECT paper_id, year, rel_dir FROM paper_folders "
                f"WHERE paper_id IN ({placeholders}) AND status = 'v02'",
                chunk,
            ).fetchall():
                if str(rel_dir) not in excl:
                    partner_years[str(pid)] = yr
        return partner_rows, partner_years

    def check_contributor_slug_collisions(self, contributor: str | None, *, exclude_rel_dirs: set[str] | None = None) -> None:
        if contributor is None:
            return
        slug = _contributor_slug(contributor)
        if not _SAFE_SLUG_RE.fullmatch(slug):
            raise ValueError(f"unsafe contributor slug {slug!r} for {contributor!r}")
        if self._conn is None:
            return
        excl = exclude_rel_dirs or set()
        rows = self._conn.execute(
            "SELECT DISTINCT contributor, rel_dir FROM paper_folders WHERE contributor_slug = ? AND status != 'excluded'",
            (slug,),
        ).fetchall()
        others = {
            str(c)
            for c, rel_dir in rows
            if c is not None and str(rel_dir) not in excl and str(c).casefold() != contributor.casefold()
        }
        if others:
            # Matches web/build.py:_contributor_slug_map disambiguation; verify hashed fallback is valid too.
            fallback = f"contributor-{hashlib.sha256(contributor.encode('utf-8')).hexdigest()[:10]}"
            if not _SAFE_SLUG_RE.fullmatch(fallback):
                raise ValueError(f"unsafe fallback contributor slug {fallback!r}")

    def check_no_demo_papers(self, demo_ids: set[str], *, exclude_rel_dirs: set[str] | None = None) -> None:
        if self._conn is None or not demo_ids:
            return
        excl = exclude_rel_dirs or set()
        did_list = sorted(demo_ids)
        for i in range(0, len(did_list), _SQL_CHUNK):
            chunk = did_list[i : i + _SQL_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            for rel_dir, pid in self._conn.execute(
                f"SELECT rel_dir, paper_id FROM paper_folders WHERE paper_id IN ({placeholders})",
                chunk,
            ).fetchall():
                if str(rel_dir) not in excl:
                    raise ValueError(f"{rel_dir} is a demo entry ({pid}); the site never renders demo entries")


def _main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Build or update the paper-gate SQLite corpus index.")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--index-path", type=Path, default=None)
    parser.add_argument(
        "--workers",
        type=int,
        default=0,
        help="Worker processes for indexing (0 = auto, capped at 4).",
    )
    args = parser.parse_args(argv)
    if args.workers < 0:
        raise ValueError("--workers must be >= 0")
    workers = min(os.cpu_count() or 1, 4) if args.workers == 0 else args.workers
    root = args.repo_root.resolve()
    reg = Registry.load(root)
    try:
        idx = CorpusIndex.open_or_build(root, reg, index_path=args.index_path, workers=workers)
        idx.close()
    finally:
        reg.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
