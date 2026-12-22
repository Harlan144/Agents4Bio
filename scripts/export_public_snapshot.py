#!/usr/bin/env python3
"""Export an open-core a4b_map.sqlite snapshot into deterministic Parquet and tar.gz shards."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile
from typing import Any, Iterator

import pyarrow as pa
import pyarrow.parquet as pq

SCHEMA_VERSION = 1
CHUNK_ROWS = 50_000
IO_CHUNK_BYTES = 1 << 20
DEFAULT_SHARD_SIZE = 1000
GZIP_COMPRESSLEVEL = 6
_HEX_COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")

REQUIRED_TABLES: tuple[str, ...] = (
    "meta",
    "papers",
    "nodes",
    "links",
    "claims",
    "method_performance_claims",
    "two_paper_edges",
)

# (table_name, order_by_column, require_non_empty)
EXPORT_TABLES: tuple[tuple[str, str, bool], ...] = (
    ("papers", "paper_id", True),
    ("claims", "claim_id", True),
    ("nodes", "node_id", True),
    ("links", "link_id", True),
    ("method_performance_claims", "claim_id", False),
    ("two_paper_edges", "edge_key", False),
)

ALLOWED_COLUMNS: dict[str, tuple[str, ...]] = {
    "papers": (
        "paper_id",
        "title",
        "journal",
        "year",
        "doi",
        "pmid",
        "pmcid",
        "url",
        "schema_version",
        "access_status",
        "license",
        "retracted",
        "contributor_handle",
        "entry_rel",
        "claim_count",
        "added_at",
    ),
    "claims": (
        "claim_id",
        "paper_id",
        "claim_kind",
        "claim_type",
        "subject_id",
        "predicate",
        "predicate_label",
        "predicate_family",
        "direction",
        "direction_label",
        "object_id",
        "significance",
        "significance_label",
        "link_key",
        "taxon",
        "disease_context",
        "tissue_context",
        "cell_type_context",
        "context_json",
        "dataset_ids_json",
        "evidence_summary",
        "verification_status",
        "verification_status_label",
        "locator_section",
        "locator_figure_or_table",
        "study_design",
    ),
    "nodes": (
        "node_id",
        "registry_id",
        "label",
        "kind",
        "kind_label",
        "namespace",
        "taxon",
        "has_registry_id",
        "claim_count",
        "paper_count",
        "registry_source",
        "registry_type",
    ),
    "links": (
        "link_id",
        "link_key",
        "source_id",
        "target_id",
        "directed",
        "predicate_family",
        "predicate_family_label",
        "status",
        "direction_consensus",
        "directions_agree",
        "directions_json",
        "independence_rule",
        "claim_count",
        "paper_count",
        "supporting_papers",
        "context_json",
    ),
    "method_performance_claims": (
        "claim_id",
        "paper_id",
        "method_label",
        "method_version",
        "comparator_label",
        "comparator_version",
        "comparison_outcome",
        "task_label",
        "target_entity_id",
        "target_entity_label",
        "assay_ref",
        "significance",
        "evaluation_split",
        "context_id",
        "dataset_count",
        "verification_status",
        "verification_status_label",
    ),
    "two_paper_edges": (
        "edge_key",
        "edge_kind",
        "source_id",
        "target_id",
        "source_label",
        "target_label",
        "directed",
        "predicate_family",
        "predicate_family_label",
        "context_json",
        "claim_count",
        "paper_count",
        "independent_paper_count",
        "paper_ids_json",
        "papers_json",
        "directions_json",
        "directions_agree",
        "direction_status",
        "direction_counts_json",
        "independence_rule",
        "shared_authors_json",
        "recomputed_supported",
        "recomputed_status",
        "recomputed_support_json",
    ),
}

ALLOWED_PAPER_ROOT_FILES: frozenset[str] = frozenset(
    {"paper.yaml", "claims.yaml", "experiments.yaml", "links.yaml", "data.yaml"}
)

# Mirrors REPRO_REL_RE, REVIEW_REL_RE, CONFIRMATION_REL_RE, BLIND_PASS_REL_RE,
# and SAMPLE_SHEET_AUDIT_REL_RE in scripts/_paper_gate/common.py.
ALLOWED_PAPER_SUBDIR_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^reviews/[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?\.yaml$"),
    re.compile(r"^reproductions/[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?\.yaml$"),
    re.compile(r"^confirmations/[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?\.yaml$"),
    re.compile(r"^blind_passes/[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?\.yaml$"),
    re.compile(
        r"^sample_sheet_audits/[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?(?:\.[A-Za-z0-9][A-Za-z0-9_-]{0,127})?\.yaml$"
    ),
)


def _check_not_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing symlink {label}: {path}")


def _check_regular_file(path: Path, label: str) -> os.stat_result:
    _check_not_symlink(path, label)
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"required {label} not found: {path}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"refusing symlink {label}: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{label} must be a regular file: {path}")
    return st


def _sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(IO_CHUNK_BYTES), b""):
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def _ensure_safe_dir(path: Path, label: str) -> None:
    _check_not_symlink(path, label)
    if path.exists() and not path.is_dir():
        raise ValueError(f"{label} exists and is not a directory: {path}")
    path.mkdir(parents=True, exist_ok=True)


@contextmanager
def _atomic_target(dest: Path) -> Iterator[Path]:
    _check_not_symlink(dest, str(dest))
    _ensure_safe_dir(dest.parent, str(dest.parent))
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.tmp_", dir=dest.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        yield tmp_path
        os.chmod(tmp_path, 0o644)
        _check_not_symlink(dest, str(dest))
        os.replace(tmp_path, dest)
    except BaseException:
        if tmp_path.exists() or tmp_path.is_symlink():
            tmp_path.unlink(missing_ok=True)
        raise


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sqlite_type_to_arrow(declared_type: str) -> pa.DataType:
    upper = (declared_type or "").upper()
    if "INT" in upper:
        return pa.int64()
    if any(tok in upper for tok in ("REAL", "FLOA", "DOUB")):
        return pa.float64()
    if "BLOB" in upper:
        return pa.binary()
    return pa.string()


def _open_sqlite_readonly(sqlite_path: Path) -> sqlite3.Connection:
    _check_regular_file(sqlite_path, "sqlite input")
    uri = f"{sqlite_path.resolve().as_uri()}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    conn.execute("PRAGMA query_only = ON")
    return conn


def _validate_sqlite(conn: sqlite3.Connection) -> tuple[str, str, dict[str, list[tuple[str, str]]]]:
    tables = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    missing = [tbl for tbl in REQUIRED_TABLES if tbl not in tables]
    if missing:
        raise ValueError(f"sqlite snapshot missing required tables: {', '.join(missing)}")

    columns_by_table: dict[str, list[tuple[str, str]]] = {}
    for tbl in sorted(tables):
        info = conn.execute(f"PRAGMA table_info({_quote_ident(tbl)})").fetchall()
        cols = [(str(row[1]), str(row[2])) for row in info]
        lower_names = {name.lower() for name, _ in cols}
        if "quote" in lower_names:
            raise ValueError(f"privacy invariant violated: table {tbl!r} contains a 'quote' column")
        columns_by_table[tbl] = cols

    claims_cols = {name.lower() for name, _ in columns_by_table["claims"]}
    if "evidence_summary" in claims_cols:
        hit = conn.execute(
            "SELECT 1 FROM claims WHERE evidence_summary IS NOT NULL AND TRIM(evidence_summary) != '' LIMIT 1"
        ).fetchone()
        if hit is not None:
            raise ValueError("privacy invariant violated: claims.evidence_summary must be empty or null")

    meta_cols = [name for name, _ in columns_by_table["meta"]]
    for req_meta in ("build_commit", "built_at"):
        if req_meta not in meta_cols:
            raise ValueError(f"meta table missing required column {req_meta!r}")
    meta_rows = conn.execute("SELECT build_commit, built_at FROM meta").fetchall()
    if len(meta_rows) != 1:
        raise ValueError(f"expected exactly 1 row in meta table, got {len(meta_rows)}")
    build_commit = str(meta_rows[0][0] or "").strip()
    built_at = str(meta_rows[0][1] or "").strip()
    if not build_commit:
        raise ValueError("meta.build_commit must not be blank")
    if not built_at:
        raise ValueError("meta.built_at must not be blank")

    for tbl, order_col, _ in EXPORT_TABLES:
        actual_types = {name: ctype for name, ctype in columns_by_table[tbl]}
        allowed = ALLOWED_COLUMNS[tbl]
        allowed_set = set(allowed)
        unexpected = sorted(set(actual_types) - allowed_set)
        if unexpected:
            raise ValueError(
                f"privacy/schema invariant violated: table {tbl!r} contains unlisted column(s): {', '.join(unexpected)}"
            )
        missing_cols = [col for col in allowed if col not in actual_types]
        if missing_cols:
            raise ValueError(
                f"table {tbl!r} missing expected column(s): {', '.join(missing_cols)}"
            )
        if order_col not in allowed_set:
            raise ValueError(f"table {tbl!r} missing required ordering column {order_col!r}")
        columns_by_table[tbl] = [(col, actual_types[col]) for col in allowed]

    return build_commit, built_at, columns_by_table


def _export_table_parquet(
    conn: sqlite3.Connection,
    table_name: str,
    order_col: str,
    columns: list[tuple[str, str]],
    dest_path: Path,
    *,
    require_non_empty: bool,
) -> int:
    col_names = [name for name, _ in columns]
    schema = pa.schema([(name, _sqlite_type_to_arrow(ctype)) for name, ctype in columns])
    select_cols = ", ".join(_quote_ident(name) for name in col_names)
    sql = f"SELECT {select_cols} FROM {_quote_ident(table_name)} ORDER BY {_quote_ident(order_col)} ASC"

    cursor = conn.execute(sql)
    total_rows = 0
    with _atomic_target(dest_path) as tmp_path:
        writer = pq.ParquetWriter(
            str(tmp_path),
            schema,
            compression="zstd",
            use_dictionary=True,
            write_statistics=True,
        )
        try:
            while True:
                batch = cursor.fetchmany(CHUNK_ROWS)
                if not batch:
                    break
                columns_data = [
                    pa.array([row[i] for row in batch], type=schema.field(i).type)
                    for i in range(len(col_names))
                ]
                writer.write_batch(pa.RecordBatch.from_arrays(columns_data, schema=schema))
                total_rows += len(batch)
        finally:
            writer.close()

    if require_non_empty and total_rows == 0:
        dest_path.unlink(missing_ok=True)
        raise ValueError(f"required table {table_name!r} is empty")
    return total_rows


def _is_allowed_paper_file(paper_dir: PurePosixPath, rel_posix: PurePosixPath) -> bool:
    sub = rel_posix.relative_to(paper_dir)
    if len(sub.parts) == 1:
        return sub.parts[0] in ALLOWED_PAPER_ROOT_FILES
    sub_posix = sub.as_posix()
    return any(pat.fullmatch(sub_posix) for pat in ALLOWED_PAPER_SUBDIR_RES)


def _collect_paper_shards(
    papers_root: Path,
    shard_size: int,
) -> tuple[list[list[tuple[str, Path]]], list[str]]:
    if shard_size < 1:
        raise ValueError(f"--shard-size must be >= 1, got {shard_size}")
    _check_not_symlink(papers_root, "papers_root")
    if not papers_root.is_dir():
        raise FileNotFoundError(f"papers_root is not a directory: {papers_root}")

    all_files: list[tuple[PurePosixPath, Path]] = []
    paper_dirs: set[PurePosixPath] = set()
    skipped_files: list[str] = []

    def _walk(cur_dir: Path, rel_parts: tuple[str, ...]) -> None:
        entries = sorted(os.scandir(cur_dir), key=lambda e: e.name)
        for entry in entries:
            name = entry.name
            if not name or name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name:
                raise ValueError(f"unsafe entry name inside papers_root: {name!r}")
            full_path = cur_dir / name
            rel_posix = PurePosixPath(*rel_parts, name)
            st = os.lstat(full_path)
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"refusing symlink inside papers_root: {rel_posix}")
            if name.startswith("."):
                if stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode):
                    skipped_files.append(PurePosixPath("papers", rel_posix).as_posix())
                    continue
                raise ValueError(f"refusing special file inside papers_root: {rel_posix}")
            if stat.S_ISDIR(st.st_mode):
                _walk(full_path, (*rel_parts, name))
            elif stat.S_ISREG(st.st_mode):
                all_files.append((rel_posix, full_path))
                if name == "paper.yaml":
                    paper_dirs.add(PurePosixPath(*rel_parts))
            else:
                raise ValueError(f"refusing special file inside papers_root: {rel_posix}")

    _walk(papers_root, ())
    if not paper_dirs:
        raise ValueError(f"no paper.yaml directories found under papers_root: {papers_root}")

    sorted_paper_dirs = sorted(paper_dirs, key=lambda p: p.as_posix())
    for pdir in sorted_paper_dirs:
        for anc in pdir.parents:
            if anc in paper_dirs:
                raise ValueError(f"nested paper.yaml directory detected: {pdir} inside {anc}")

    files_by_paper: dict[PurePosixPath, list[tuple[str, Path]]] = {p: [] for p in sorted_paper_dirs}
    for rel_posix, full_path in all_files:
        owner: PurePosixPath | None = None
        for anc in rel_posix.parents:
            if anc in files_by_paper:
                owner = anc
                break
        if owner is None:
            raise ValueError(f"unexpected file outside paper directories in papers_root: {rel_posix}")
        arc_name = PurePosixPath("papers", rel_posix).as_posix()
        if not _is_allowed_paper_file(owner, rel_posix):
            raise ValueError(f"unexpected non-allowlisted file inside paper directory: {arc_name}")
        files_by_paper[owner].append((arc_name, full_path))

    shards: list[list[tuple[str, Path]]] = []
    for start in range(0, len(sorted_paper_dirs), shard_size):
        chunk_dirs = sorted_paper_dirs[start : start + shard_size]
        members: list[tuple[str, Path]] = []
        for pdir in chunk_dirs:
            members.extend(files_by_paper[pdir])
        members.sort(key=lambda item: item[0])
        shards.append(members)
    return shards, sorted(skipped_files)


def _write_deterministic_tar_gz(members: list[tuple[str, Path]], dest_path: Path) -> None:
    with _atomic_target(dest_path) as tmp_path:
        with tmp_path.open("wb") as raw_fh:
            with gzip.GzipFile(
                filename="",
                mode="wb",
                fileobj=raw_fh,
                compresslevel=GZIP_COMPRESSLEVEL,
                mtime=0,
            ) as gz_fh:
                with tarfile.open(fileobj=gz_fh, mode="w", format=tarfile.PAX_FORMAT) as tf:
                    for arc_name, src_path in members:
                        st = _check_regular_file(src_path, f"archive member {arc_name}")
                        ti = tarfile.TarInfo(name=arc_name)
                        ti.type = tarfile.REGTYPE
                        ti.size = st.st_size
                        ti.mode = 0o644
                        ti.uid = 0
                        ti.gid = 0
                        ti.uname = ""
                        ti.gname = ""
                        ti.mtime = 0
                        with src_path.open("rb") as src_fh:
                            tf.addfile(ti, src_fh)


def _write_deterministic_sqlite_gz(sqlite_path: Path, dest_path: Path) -> None:
    _check_regular_file(sqlite_path, "sqlite input")
    with _atomic_target(dest_path) as tmp_path:
        with tmp_path.open("wb") as raw_fh:
            with gzip.GzipFile(
                filename="",
                mode="wb",
                fileobj=raw_fh,
                compresslevel=GZIP_COMPRESSLEVEL,
                mtime=0,
            ) as gz_fh:
                with sqlite_path.open("rb") as src_fh:
                    shutil.copyfileobj(src_fh, gz_fh, length=IO_CHUNK_BYTES)


def _size_category(claim_count: int) -> str:
    if claim_count < 1_000:
        return "n<1K"
    if claim_count < 10_000:
        return "1K<n<10K"
    if claim_count < 100_000:
        return "10K<n<100K"
    if claim_count < 1_000_000:
        return "100K<n<1M"
    if claim_count < 10_000_000:
        return "1M<n<10M"
    return "10M<n<100M"


def _render_readme(
    *,
    build_commit: str,
    built_at: str,
    counts: dict[str, int],
    has_archives: bool,
    has_sqlite_gz: bool,
    archive_shard_count: int,
) -> str:
    size_cat = _size_category(counts["claims"])
    lines = [
        "---",
        "license: cc-by-4.0",
        "pretty_name: Agents4Bio Open-Core Claims Corpus",
        "task_categories:",
        "  - text-retrieval",
        "  - graph-ml",
        "size_categories:",
        f"  - {size_cat}",
        "tags:",
        "  - biology",
        "  - knowledge-graph",
        "  - scientific-claims",
        "  - parquet",
        "configs:",
    ]
    for tbl, _, _ in EXPORT_TABLES:
        lines.extend(
            [
                f"  - config_name: {tbl}",
                "    data_files:",
                "      - split: train",
                f"        path: data/{tbl}.parquet",
            ]
        )
    if has_archives:
        quote_note = (
            "Structured Parquet tables contain no paper quotes and no free-text `evidence_summary` fields. "
            "Source YAML archives under `archives/papers_XXXX.tar.gz` preserve source YAML files "
            "(`claims.yaml`, `experiments.yaml`, `reviews/*.yaml`) verbatim, "
            "including short quoted locator sentences for open-access reuse entries (`CC0` or `CC BY`, "
            "`access_status: open_access_reuse`); those sentences remain the authors' text under each "
            "paper's own license and are not relicensed under CC BY 4.0 (see `LICENSE-DATA.md`)."
        )
    else:
        quote_note = (
            "Structured Parquet tables contain no paper quotes and no free-text `evidence_summary` fields."
        )

    lines.extend(
        [
            "---",
            "",
            "# Agents4Bio Open-Core Claims Corpus",
            "",
            "Deterministic Parquet snapshot exported from the 6 core normalized tables of `a4b_map.sqlite`.",
            "Auxiliary SQLite tables (`claim_diseases`, `open_targets_derived`, `node_clusters`, `node_cluster_members`, `link_bundles`, `link_bundle_members`, `unresolved_term_candidates`) are not exported to Parquet.",
            "",
            quote_note,
            "",
            f"- **Build commit:** `{build_commit}`",
            f"- **Built at:** `{built_at}`",
            "- **License:** CC BY 4.0 for project-authored structured records; upstream registry/ontology terms and open-access paper quotes retain their own licenses (see `LICENSE-DATA.md`).",
            "",
            "## Table Counts",
            "",
            "| Table | Rows | File |",
            "| --- | ---: | --- |",
        ]
    )
    for tbl, _, _ in EXPORT_TABLES:
        lines.append(f"| `{tbl}` | {counts[tbl]:,} | `data/{tbl}.parquet` |")
    if has_archives:
        lines.extend(
            [
                "",
                f"Sharded source YAML archives: {archive_shard_count} shard(s) under `archives/papers_XXXX.tar.gz`.",
            ]
        )
    if has_sqlite_gz:
        lines.extend(
            [
                "",
                "Compressed SQLite bundle: `a4b_map.sqlite.gz`.",
            ]
        )
    lines.extend(
        [
            "",
            "## Quick Load",
            "",
            "### DuckDB",
            "",
            "```sql",
            "SELECT claim_id, paper_id, subject_id, predicate, direction, object_id",
            "FROM 'data/claims.parquet'",
            "LIMIT 10;",
            "```",
            "",
            "### pandas",
            "",
            "```python",
            "import pandas as pd",
            "",
            'papers = pd.read_parquet("data/papers.parquet")',
            'claims = pd.read_parquet("data/claims.parquet")',
            "```",
            "",
            "### Hugging Face `datasets`",
            "",
            "```python",
            "from datasets import load_dataset",
            "",
            'claims = load_dataset("<OWNER>/<DATASET_REPO>", "claims", split="train")',
            'papers = load_dataset("<OWNER>/<DATASET_REPO>", "papers", split="train")',
            "```",
            "",
            "## Integrity Verification",
            "",
            "Verify every file in the snapshot directory with:",
            "",
            "```bash",
            "sha256sum -c SHA256SUMS",
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def _validate_build_commit(value: str, label: str) -> str:
    if not isinstance(value, str) or not _HEX_COMMIT_RE.fullmatch(value):
        raise ValueError(f"{label} must be a 7-40 char lowercase hex SHA, got {value!r}")
    return value


def export_public_snapshot(
    *,
    sqlite_path: Path,
    license_file: Path,
    out_dir: Path,
    papers_root: Path | None = None,
    shard_size: int = DEFAULT_SHARD_SIZE,
    include_sqlite_gz: bool = False,
    build_commit: str | None = None,
) -> dict[str, Any]:
    _check_regular_file(sqlite_path, "sqlite input")
    _check_regular_file(license_file, "license file")
    _check_not_symlink(out_dir, "out_dir")
    if papers_root is not None:
        _check_not_symlink(papers_root, "papers_root")
    if shard_size < 1:
        raise ValueError(f"--shard-size must be >= 1, got {shard_size}")
    if build_commit is not None:
        _validate_build_commit(build_commit, "--build-commit")

    conn = _open_sqlite_readonly(sqlite_path)
    try:
        db_build_commit, built_at, columns_by_table = _validate_sqlite(conn)
        resolved_commit = (
            _validate_build_commit(db_build_commit, "meta.build_commit")
            if build_commit is None
            else build_commit
        )
        _ensure_safe_dir(out_dir, "out_dir")
        data_dir = out_dir / "data"
        _ensure_safe_dir(data_dir, "out_dir/data")

        produced_paths: list[str] = []
        counts: dict[str, int] = {}
        for tbl, order_col, require_non_empty in EXPORT_TABLES:
            dest = data_dir / f"{tbl}.parquet"
            counts[tbl] = _export_table_parquet(
                conn,
                tbl,
                order_col,
                columns_by_table[tbl],
                dest,
                require_non_empty=require_non_empty,
            )
            produced_paths.append(f"data/{tbl}.parquet")
    finally:
        conn.close()

    archive_shard_count = 0
    archived_paper_count = 0
    skipped_archive_files: list[str] = []
    if papers_root is not None:
        shards, skipped_archive_files = _collect_paper_shards(papers_root, shard_size)
        if skipped_archive_files:
            sample = ", ".join(skipped_archive_files[:10])
            suffix = f" (+{len(skipped_archive_files) - 10} more)" if len(skipped_archive_files) > 10 else ""
            print(
                f"WARNING: skipped {len(skipped_archive_files)} hidden entry/entries under papers_root: {sample}{suffix}",
                file=sys.stderr,
            )
        archives_dir = out_dir / "archives"
        _ensure_safe_dir(archives_dir, "out_dir/archives")
        for idx, members in enumerate(shards):
            rel_name = f"archives/papers_{idx:04d}.tar.gz"
            _write_deterministic_tar_gz(members, out_dir / rel_name)
            produced_paths.append(rel_name)
        archive_shard_count = len(shards)
        archived_paper_count = sum(
            1 for members in shards for arc_name, _ in members if arc_name.endswith("/paper.yaml")
        )

    if include_sqlite_gz:
        _write_deterministic_sqlite_gz(sqlite_path, out_dir / "a4b_map.sqlite.gz")
        produced_paths.append("a4b_map.sqlite.gz")

    lic_dest = out_dir / "LICENSE-DATA.md"
    with _atomic_target(lic_dest) as tmp_path:
        shutil.copyfile(license_file, tmp_path)
    produced_paths.append("LICENSE-DATA.md")

    readme_text = _render_readme(
        build_commit=resolved_commit,
        built_at=built_at,
        counts=counts,
        has_archives=papers_root is not None,
        has_sqlite_gz=include_sqlite_gz,
        archive_shard_count=archive_shard_count,
    )
    readme_dest = out_dir / "README.md"
    with _atomic_target(readme_dest) as tmp_path:
        tmp_path.write_text(readme_text, encoding="utf-8")
    produced_paths.append("README.md")

    manifest_files: list[dict[str, Any]] = []
    for rel_path in sorted(produced_paths):
        digest, size_bytes = _sha256_file(out_dir / rel_path)
        manifest_files.append({"path": rel_path, "size_bytes": size_bytes, "sha256": digest})

    manifest_counts: dict[str, int] = dict(counts)
    if papers_root is not None:
        manifest_counts["archive_shard_count"] = archive_shard_count
        manifest_counts["archived_paper_count"] = archived_paper_count
        manifest_counts["skipped_archive_file_count"] = len(skipped_archive_files)

    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "build_commit": resolved_commit,
        "built_at": built_at,
        "pyarrow_version": pa.__version__,
        "counts": manifest_counts,
        "files": manifest_files,
    }
    manifest_dest = out_dir / "snapshot_manifest.json"
    with _atomic_target(manifest_dest) as tmp_path:
        tmp_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    checksum_entries = [(item["path"], item["sha256"]) for item in manifest_files]
    checksum_entries.sort(key=lambda item: item[0])

    sums_dest = out_dir / "SHA256SUMS"
    with _atomic_target(sums_dest) as tmp_path:
        tmp_path.write_text(
            "".join(f"{digest}  {rel_path}\n" for rel_path, digest in checksum_entries),
            encoding="utf-8",
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "build_commit": resolved_commit,
        "built_at": built_at,
        "counts": manifest_counts,
        "file_count": len(checksum_entries),
        "total_bytes": sum(item["size_bytes"] for item in manifest_files),
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export a4b_map.sqlite into deterministic Zstd Parquet tables, optional sharded paper archives, and integrity manifests."
    )
    parser.add_argument("--sqlite", required=True, help="Path to input a4b_map.sqlite (read-only).")
    parser.add_argument("--license-file", required=True, help="Path to LICENSE-DATA.md.")
    parser.add_argument("--out-dir", required=True, help="Destination snapshot directory.")
    parser.add_argument("--papers-root", default=None, help="Optional papers/ root to pack into sharded tar.gz archives.")
    parser.add_argument("--shard-size", type=int, default=DEFAULT_SHARD_SIZE, help="Papers per tar.gz shard (default: 1000).")
    parser.add_argument("--include-sqlite-gz", action="store_true", help="Also emit deterministic a4b_map.sqlite.gz.")
    parser.add_argument("--build-commit", default=None, help="Optional 7-40 char lowercase hex commit SHA overriding meta.build_commit.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    summary = export_public_snapshot(
        sqlite_path=Path(args.sqlite),
        license_file=Path(args.license_file),
        out_dir=Path(args.out_dir),
        papers_root=Path(args.papers_root) if args.papers_root is not None else None,
        shard_size=args.shard_size,
        include_sqlite_gz=bool(args.include_sqlite_gz),
        build_commit=args.build_commit,
    )
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
