"""Repeatable quarterly Open Targets release import with ChEMBL-to-ChEBI mapping and layer isolation."""

from __future__ import annotations

import collections
from collections.abc import Iterable, Mapping, Sequence
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any

from a4b._sqlite import sqlite3  # noqa: F401  (must precede pyarrow)

import pyarrow as pa
import yaml

from a4b._common import (
    LAYERS,
    extract_ot_meta_release,
    load_chembl_to_chebi_crosswalk,
    quarterly_release_sort_key,
    read_regular_file,
    releases_equivalent,
    validate_quarterly_release,
)
from a4b.compiler import _check_contributed_layers, compile_edge_views
from a4b.imports import (
    ID_COLUMN,
    LICENCE_TABLE,
    SCHEMAS,
    _collect_raw_slice_sources,
    _load_raw,
    build_open_targets_tables,
    load_licence_table,
    normalise_curie,
    read_table,
    restricted_sources_from_licence_table,
    validate_disallowed_sources,
    validate_table,
    write_table,
)

QUARTERLY_FORMAT = "open_targets_quarterly_v1"
DISEASE_ID_RE = re.compile(r"^[A-Za-z]+[:_][0-9]+$")
SAFE_JSON_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+\.json$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
EXCL_HEADERS = ["table", "source", "licence_layer", "reason", "count", "examples"]


def _reject_nonfinite(constant: str) -> Any:
    raise ValueError(f"non-finite JSON constant {constant!r} is not allowed")


def _refuse_symlink(path: Path, label: str | None = None) -> Path:
    desc = label or str(path)
    if path.is_symlink():
        raise ValueError(f"{desc} is a symlink; refused")
    return path


def _refuse_symlink_ancestors(path: Path, stop_at: Path | None = None) -> None:
    cur = path
    while True:
        if cur.is_symlink():
            raise ValueError(f"{cur} is a symlink; refused")
        if stop_at is not None and cur == stop_at:
            break
        if cur.parent == cur:
            break
        cur = cur.parent


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _verify_raw_slice_dir(raw_dir: Path, expected_disease_id: str | None = None) -> dict[str, Any]:
    _refuse_symlink(raw_dir, f"raw slice {raw_dir}")
    if not raw_dir.exists():
        raise FileNotFoundError(f"raw slice directory does not exist: {raw_dir}")
    if not raw_dir.is_dir():
        raise ValueError(f"raw slice path is not a directory: {raw_dir}")

    manifest_path = raw_dir / "manifest.json"
    if not manifest_path.exists() and not manifest_path.is_symlink():
        raise FileNotFoundError(f"{manifest_path} is missing")
    try:
        manifest = json.loads(read_regular_file(manifest_path).decode("utf-8"), parse_constant=_reject_nonfinite)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"{manifest_path} is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ValueError(f"{manifest_path} must contain a JSON object")

    for req_key in ("disease_id", "release", "requests", "sha256", "top_genes"):
        if req_key not in manifest:
            raise ValueError(f"{manifest_path} missing required key {req_key!r}")

    raw_did = manifest["disease_id"]
    if not isinstance(raw_did, str) or not DISEASE_ID_RE.fullmatch(raw_did):
        raise ValueError(f"{manifest_path} has invalid disease_id {raw_did!r}")
    if expected_disease_id is not None and normalise_curie(raw_did) != normalise_curie(expected_disease_id):
        raise ValueError(f"{manifest_path} disease_id is {raw_did!r}, expected {expected_disease_id!r}")

    requests = manifest["requests"]
    sha_map = manifest["sha256"]
    top_genes = manifest["top_genes"]
    if not isinstance(requests, list) or not isinstance(sha_map, dict) or not isinstance(top_genes, list):
        raise ValueError(f"{manifest_path} has invalid requests/sha256/top_genes types")

    seen_files: list[str] = []
    seen_kinds: set[str] = set()
    expr_genes: set[str] = set()
    for req in requests:
        if not isinstance(req, dict) or "file" not in req or "kind" not in req:
            raise ValueError(f"{manifest_path} contains malformed request entry {req!r}")
        fname = req["file"]
        if (
            not isinstance(fname, str)
            or not SAFE_JSON_NAME_RE.fullmatch(fname)
            or fname.startswith(".")
            or fname == "manifest.json"
        ):
            raise ValueError(f"{manifest_path} names an unsafe file {fname!r}")
        if fname in seen_files:
            raise ValueError(f"{manifest_path} lists duplicate request file {fname!r}")
        seen_files.append(fname)
        seen_kinds.add(req["kind"])
        if req["kind"] == "expression":
            gene = (req.get("variables") or {}).get("gene")
            if isinstance(gene, str):
                expr_genes.add(gene)

    for required_kind in ("meta", "associations", "drugs"):
        if required_kind not in seen_kinds:
            raise ValueError(f"{manifest_path} has no {required_kind!r} request")
    missing_expr = [g for g in top_genes if g not in expr_genes]
    if missing_expr:
        raise ValueError(f"{manifest_path} missing expression requests for top genes {missing_expr[:5]}")

    for fname, digest in sha_map.items():
        if not isinstance(fname, str) or not SAFE_JSON_NAME_RE.fullmatch(fname) or fname.startswith(".") or fname == "manifest.json":
            raise ValueError(f"{manifest_path} sha256 names an unsafe file {fname!r}")
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            raise ValueError(f"{manifest_path} has invalid sha256 digest for {fname!r}")

    if set(seen_files) != set(sha_map):
        raise ValueError(f"{manifest_path} requests and sha256 keys differ")

    actual_files: set[str] = set()
    for entry in sorted(raw_dir.iterdir(), key=lambda p: p.name):
        _refuse_symlink(entry)
        if entry.is_dir():
            raise ValueError(f"{entry} is an unexpected subdirectory in raw slice")
        if entry.name != "manifest.json":
            actual_files.add(entry.name)

    missing = sorted(set(sha_map) - actual_files)
    if missing:
        raise ValueError(f"{raw_dir}: missing expected raw file(s): {missing[:10]}")
    extra = sorted(actual_files - set(sha_map))
    if extra:
        raise ValueError(f"{raw_dir}: unexpected extra file(s): {extra[:10]}")

    meta_files = {req["file"] for req in requests if req["kind"] == "meta"}
    parsed_meta: dict[str, Any] = {}
    for fname in sorted(sha_map):
        data = read_regular_file(raw_dir / fname)
        got = _sha256_bytes(data)
        if got != sha_map[fname]:
            raise ValueError(f"{raw_dir / fname}: sha256 mismatch (expected {sha_map[fname]}, got {got})")
        try:
            doc = json.loads(data.decode("utf-8"), parse_constant=_reject_nonfinite)
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"{raw_dir / fname} is not valid UTF-8 JSON: {exc}") from exc
        if fname in meta_files:
            parsed_meta[fname] = doc

    raw_rel = manifest["release"]
    validate_quarterly_release(raw_rel)
    for mfile in sorted(meta_files):
        resp = parsed_meta[mfile].get("response") if isinstance(parsed_meta[mfile], dict) else None
        meta_rel = extract_ot_meta_release(resp, label=f"{raw_dir / mfile}")
        if not releases_equivalent(raw_rel, meta_rel):
            raise ValueError(
                f"{raw_dir}: manifest release {raw_rel!r} does not match meta.json dataVersion {meta_rel!r}"
            )

    return manifest


def _resolve_manifest_path(base_dir: Path, raw_ref: Any, label: str) -> Path:
    if not isinstance(raw_ref, str) or not raw_ref.strip():
        raise ValueError(f"{label} must be a non-empty path string, got {raw_ref!r}")
    p = Path(raw_ref)
    resolved = p if p.is_absolute() else (base_dir / p)
    _refuse_symlink_ancestors(resolved, stop_at=base_dir if not p.is_absolute() else None)
    return resolved


def load_quarterly_manifest(manifest_path: str | Path) -> dict[str, Any]:
    """Load and validate a bulk quarterly Open Targets import manifest (JSON or YAML)."""
    mp = Path(manifest_path)
    _refuse_symlink(mp, "quarterly manifest")
    raw_bytes = read_regular_file(mp)
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{mp} is not valid UTF-8: {exc}") from exc

    if mp.suffix.lower() == ".json":
        try:
            doc = json.loads(text, parse_constant=_reject_nonfinite)
        except ValueError as exc:
            raise ValueError(f"{mp} is not valid JSON: {exc}") from exc
    else:
        try:
            doc = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ValueError(f"{mp} is not valid YAML: {exc}") from exc

    if not isinstance(doc, dict):
        raise ValueError(f"{mp} must contain a mapping/object")

    base_dir = mp.parent
    rel = doc.get("release")
    if rel is not None:
        rel = validate_quarterly_release(rel)

    raw_diseases = doc.get("diseases")
    if not isinstance(raw_diseases, list) or not raw_diseases:
        raise ValueError(f"{mp}: 'diseases' must be a non-empty list")

    entries: list[dict[str, Any]] = []
    seen_dirs: set[Path] = set()
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_diseases):
        if isinstance(item, str):
            raw_dir = _resolve_manifest_path(base_dir, item, f"diseases[{idx}]")
            expected_id = None
        elif isinstance(item, dict):
            raw_dir = _resolve_manifest_path(base_dir, item.get("raw_dir"), f"diseases[{idx}].raw_dir")
            expected_id = item.get("disease_id")
            if expected_id is not None:
                if not isinstance(expected_id, str) or not DISEASE_ID_RE.fullmatch(expected_id):
                    raise ValueError(f"{mp}: diseases[{idx}].disease_id invalid: {expected_id!r}")
                norm_id = normalise_curie(expected_id)
                assert norm_id is not None
                if norm_id in seen_ids:
                    raise ValueError(f"{mp}: duplicate disease_id {norm_id!r}")
                seen_ids.add(norm_id)
        else:
            raise ValueError(f"{mp}: diseases[{idx}] must be a path string or mapping")
        real_dir = raw_dir.resolve()
        if real_dir in seen_dirs:
            raise ValueError(f"{mp}: duplicate raw_dir {raw_dir}")
        seen_dirs.add(real_dir)
        entries.append({"raw_dir": raw_dir, "disease_id": expected_id})

    contributed: list[Path] = []
    raw_contrib = doc.get("contributed")
    if raw_contrib is not None:
        if not isinstance(raw_contrib, list):
            raise ValueError(f"{mp}: 'contributed' must be a list of paths")
        for idx, cpath in enumerate(raw_contrib):
            contributed.append(_resolve_manifest_path(base_dir, cpath, f"contributed[{idx}]"))

    combine: list[str] | None = None
    raw_combine = doc.get("combine")
    if raw_combine is not None:
        if not isinstance(raw_combine, list) or not all(isinstance(x, str) for x in raw_combine):
            raise ValueError(f"{mp}: 'combine' must be a list of layer names")
        bad = sorted(set(raw_combine) - set(LAYERS))
        if bad:
            raise ValueError(f"{mp}: unknown layers in 'combine': {bad}")
        combine = list(raw_combine)

    disallowed: list[str] = []
    raw_disallowed = doc.get("disallowed_sources")
    if raw_disallowed is not None:
        if not isinstance(raw_disallowed, list) or not all(isinstance(x, str) and x.strip() for x in raw_disallowed):
            raise ValueError(f"{mp}: 'disallowed_sources' must be a list of non-empty strings")
        disallowed = [x.strip() for x in raw_disallowed]

    raw_inc_restricted = doc.get("include_restricted_sources", False)
    if not isinstance(raw_inc_restricted, bool):
        raise ValueError(f"{mp}: 'include_restricted_sources' must be a boolean")

    crosswalk: Path | None = None
    if doc.get("chembl_crosswalk") is not None:
        crosswalk = _resolve_manifest_path(base_dir, doc["chembl_crosswalk"], "chembl_crosswalk")

    return {
        "release": rel,
        "diseases": entries,
        "contributed": contributed,
        "combine": combine,
        "disallowed_sources": disallowed,
        "include_restricted_sources": raw_inc_restricted,
        "chembl_crosswalk": crosswalk,
    }


def _merge_tables_by_id(tables: list[pa.Table], name: str) -> tuple[pa.Table, int]:
    id_col = ID_COLUMN[name]
    merged: dict[str, dict[str, Any]] = {}
    deduped_count = 0
    for tbl in tables:
        for row in tbl.to_pylist():
            rid = row[id_col]
            existing = merged.get(rid)
            if existing is None:
                merged[rid] = row
            elif existing == row:
                deduped_count += 1
            else:
                raise ValueError(f"{name} table: conflicting duplicate {id_col}={rid!r} across slices")
    rows = [merged[k] for k in sorted(merged)]
    out_tbl = pa.Table.from_pylist(rows, schema=SCHEMAS[name])
    validate_table(out_tbl, name)
    return out_tbl, deduped_count


def _merge_contributed_tables(
    persisted_path: Path | None,
    extra_paths: Sequence[Path],
) -> tuple[pa.Table | None, int]:
    loaded: list[pa.Table] = []
    if persisted_path is not None:
        _refuse_symlink(persisted_path, "persisted contributed assertions")
        if persisted_path.exists():
            loaded.append(read_table(persisted_path, "assertions"))
    for p in extra_paths:
        _refuse_symlink(p, f"contributed file {p}")
        if not p.is_file():
            raise FileNotFoundError(f"contributed assertions file does not exist: {p}")
        loaded.append(read_table(p, "assertions"))

    if not loaded:
        return None, 0
    _check_contributed_layers(loaded)

    by_id: dict[str, dict[str, Any]] = {}
    for tbl in loaded:
        for row in tbl.to_pylist():
            aid = row["assertion_id"]
            prev = by_id.get(aid)
            if prev is None:
                by_id[aid] = row
            elif prev != row:
                raise ValueError(
                    f"contributed assertion_id {aid!r} has conflicting content; rows are never overwritten"
                )
    rows = [by_id[k] for k in sorted(by_id)]
    if not rows:
        return None, 0
    merged = pa.Table.from_pylist(rows, schema=SCHEMAS["assertions"])
    validate_table(merged, "assertions")
    return merged, len(rows)


def _write_json_atomic(path: Path, payload: Any) -> bytes:
    data = (json.dumps(payload, indent=2, sort_keys=False) + "\n").encode("utf-8")
    fd, tmp_str = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    os.close(fd)
    tmp = Path(tmp_str)
    try:
        tmp.write_bytes(data)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    return data


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    fd, tmp_str = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    os.close(fd)
    tmp = Path(tmp_str)
    try:
        tmp.write_bytes(data)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _swap_dir_atomic(staged_dir: Path, dest_dir: Path) -> None:
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if dest_dir.exists():
        backup = dest_dir.parent / f".{dest_dir.name}.old.{os.getpid()}"
        if backup.exists():
            shutil.rmtree(backup)
        os.rename(dest_dir, backup)
    try:
        os.rename(staged_dir, dest_dir)
    except Exception:
        if backup is not None and backup.exists() and not dest_dir.exists():
            os.rename(backup, dest_dir)
        raise
    else:
        if backup is not None and backup.exists():
            shutil.rmtree(backup)


def _verify_sqlite_views(views_dir: Path, expected_files: Iterable[str]) -> dict[str, dict[str, Any]]:
    _refuse_symlink(views_dir, f"views dir {views_dir}")
    summary: dict[str, dict[str, Any]] = {}
    for fname in sorted(expected_files):
        db_path = views_dir / fname
        _refuse_symlink(db_path, f"view {db_path}")
        if not db_path.is_file():
            raise FileNotFoundError(f"missing compiled view {db_path}")
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            qc = conn.execute("PRAGMA quick_check").fetchone()
            if not qc or qc[0] != "ok":
                raise ValueError(f"{db_path}: PRAGMA quick_check failed: {qc!r}")
            meta = {k: v for k, v in conn.execute("SELECT key, value FROM view_meta")}
            allowed = {x for x in (meta.get("layers") or "").split(",") if x}
            if not allowed or allowed - set(LAYERS):
                raise ValueError(f"{db_path}: invalid view_meta.layers {allowed!r}")
            for tbl in ("edges", "levels"):
                found_layers = {r[0] for r in conn.execute(f"SELECT DISTINCT licence_layer FROM {tbl}")}
                if found_layers - allowed:
                    raise ValueError(
                        f"{db_path}.{tbl} holds disallowed layer(s) {sorted(found_layers - allowed)}"
                    )
            n_edges = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
            n_levels = conn.execute("SELECT COUNT(*) FROM levels").fetchone()[0]
            summary[fname] = {
                "layers": sorted(allowed, key=LAYERS.index),
                "licence_label": meta.get("licence_label", ""),
                "n_edges": int(n_edges),
                "n_levels": int(n_levels),
            }
        finally:
            conn.close()
    return summary


def _content_signature(manifest: dict[str, Any]) -> dict[str, Any]:
    return {
        "format": manifest.get("format"),
        "release": manifest.get("release"),
        "diseases": manifest.get("diseases"),
        "combined_layers": manifest.get("combined_layers"),
        "disallowed_sources": manifest.get("disallowed_sources"),
        "include_restricted_sources": bool(manifest.get("include_restricted_sources", False)),
        "restricted_sources_excluded_by_default": manifest.get("restricted_sources_excluded_by_default"),
        "chembl_crosswalk_sha256": manifest.get("chembl_crosswalk_sha256"),
        "n_assertions_imported": manifest.get("n_assertions_imported"),
        "n_assertions_contributed": manifest.get("n_assertions_contributed"),
        "n_evidence": manifest.get("n_evidence"),
        "n_levels": manifest.get("n_levels"),
        "drug_id_mapping": manifest.get("drug_id_mapping"),
        "excluded_restricted_sources": manifest.get("excluded_restricted_sources"),
        "excluded_disallowed_sources": manifest.get("excluded_disallowed_sources"),
        "exclusions": manifest.get("exclusions"),
        "contributed_assertion_ids": manifest.get("contributed_assertion_ids"),
        "views": manifest.get("views"),
        "stable_sha256": {
            k: v
            for k, v in (manifest.get("sha256") or {}).items()
            if not k.startswith("views/")
        },
    }


def _collect_dir_sha256(root: Path) -> dict[str, str]:
    _refuse_symlink(root)
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dpath = Path(dirpath)
        _refuse_symlink(dpath)
        dirnames.sort()
        for dname in dirnames:
            _refuse_symlink(dpath / dname)
        for fname in sorted(filenames):
            p = dpath / fname
            _refuse_symlink(p)
            rel = p.relative_to(root).as_posix()
            if rel == "release_manifest.json":
                continue
            out[rel] = _sha256_bytes(read_regular_file(p))
    return out


def _resolve_canonical_release_tag(releases_dir: Path, chosen_rel: str) -> str:
    if not releases_dir.exists():
        return chosen_rel
    _refuse_symlink(releases_dir)
    if not releases_dir.is_dir():
        raise ValueError(f"{releases_dir} is not a directory")
    matches: list[str] = []
    for entry in sorted(releases_dir.iterdir(), key=lambda p: p.name):
        _refuse_symlink(entry)
        if entry.is_dir() and releases_equivalent(entry.name, chosen_rel):
            matches.append(entry.name)
    if len(matches) > 1:
        raise ValueError(
            f"{releases_dir} contains duplicate equivalent release directories for {chosen_rel!r}: {matches}"
        )
    return matches[0] if matches else chosen_rel


def _resolve_deterministic_imported_at(verified_slices: Sequence[tuple[str, Path, dict[str, Any]]]) -> str:
    fetched_times: list[datetime] = []
    all_have_fetched_at = True
    for _, rdir, raw_manifest in verified_slices:
        raw_ts = raw_manifest.get("fetched_at")
        if isinstance(raw_ts, str) and raw_ts.strip():
            try:
                dt = datetime.fromisoformat(raw_ts.strip())
            except ValueError as exc:
                raise ValueError(f"{rdir / 'manifest.json'}: invalid fetched_at timestamp {raw_ts!r}") from exc
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            fetched_times.append(dt.astimezone(timezone.utc))
        else:
            all_have_fetched_at = False
    if all_have_fetched_at and fetched_times:
        return max(fetched_times).isoformat(timespec="seconds")
    epoch = (os.environ.get("SOURCE_DATE_EPOCH") or "").strip()
    if epoch:
        if not epoch.isdigit():
            raise ValueError(f"SOURCE_DATE_EPOCH must be a non-negative integer, got {epoch!r}")
        return datetime.fromtimestamp(int(epoch), tz=timezone.utc).isoformat(timespec="seconds")
    if fetched_times:
        return max(fetched_times).isoformat(timespec="seconds")
    raise ValueError(
        "cannot determine deterministic imported_at: raw slice manifest.json lacks fetched_at and SOURCE_DATE_EPOCH is unset"
    )


def verify_quarterly_release_dir(release_dir: str | Path) -> dict[str, Any]:
    """Verify one quarterly release snapshot directory (manifest, SHA-256s, Parquet schemas, SQLite views)."""
    rdir = Path(release_dir)
    _refuse_symlink_ancestors(rdir)
    _refuse_symlink(rdir, f"release dir {rdir}")
    if not rdir.is_dir():
        raise FileNotFoundError(f"release directory does not exist: {rdir}")
    mpath = rdir / "release_manifest.json"
    _refuse_symlink(mpath)
    manifest = json.loads(read_regular_file(mpath).decode("utf-8"), parse_constant=_reject_nonfinite)
    if not isinstance(manifest, dict) or manifest.get("format") != QUARTERLY_FORMAT:
        raise ValueError(f"{mpath}: invalid format {manifest.get('format') if isinstance(manifest, dict) else None!r}")
    validate_quarterly_release(manifest.get("release"))

    expected_sha = manifest.get("sha256")
    if not isinstance(expected_sha, dict) or not expected_sha:
        raise ValueError(f"{mpath}: missing sha256 map")
    actual_sha = _collect_dir_sha256(rdir)
    if set(actual_sha) != set(expected_sha):
        raise ValueError(
            f"{rdir}: file set mismatch (missing={sorted(set(expected_sha) - set(actual_sha))}, "
            f"extra={sorted(set(actual_sha) - set(expected_sha))})"
        )
    for rel, digest in expected_sha.items():
        if actual_sha[rel] != digest:
            raise ValueError(f"{rdir / rel}: sha256 mismatch")

    for name in ("assertions", "evidence", "levels"):
        read_table(rdir / "tables" / f"{name}.parquet", name)

    view_files = [f"edges_{layer}.sqlite" for layer in LAYERS]
    if manifest.get("combined_layers"):
        view_files.append("edges_combined.sqlite")
    _verify_sqlite_views(rdir / "views", view_files)
    return manifest


def verify_quarterly_release_root(out_root: str | Path) -> dict[str, Any]:
    """Verify all quarterly release snapshots and the active current/ view under out_root."""
    root = Path(out_root)
    _refuse_symlink_ancestors(root)
    _refuse_symlink(root, f"out_root {root}")
    if not root.is_dir():
        raise FileNotFoundError(f"quarterly release root does not exist: {root}")
    releases_dir = root / "releases"
    current_dir = root / "current"
    _refuse_symlink(releases_dir)
    _refuse_symlink(current_dir)
    if not releases_dir.is_dir() or not current_dir.is_dir():
        raise ValueError(f"{root}: missing releases/ or current/ directory")

    verified_releases: dict[str, Any] = {}
    seen_equiv: list[str] = []
    for entry in sorted(releases_dir.iterdir(), key=lambda p: p.name):
        _refuse_symlink(entry)
        if not entry.is_dir():
            raise ValueError(f"{releases_dir}: unexpected non-directory {entry.name}")
        for prev in seen_equiv:
            if releases_equivalent(prev, entry.name):
                raise ValueError(f"{releases_dir}: duplicate equivalent release directories {prev!r} and {entry.name!r}")
        seen_equiv.append(entry.name)
        manifest = verify_quarterly_release_dir(entry)
        if not releases_equivalent(entry.name, manifest["release"]):
            raise ValueError(f"{entry}: release_manifest.json release {manifest['release']!r} != folder {entry.name!r}")
        verified_releases[entry.name] = manifest

    current_manifest = verify_quarterly_release_dir(current_dir)
    contrib_path = root / "contributed" / "contributed_assertions.parquet"
    if (root / "contributed").exists():
        _refuse_symlink(root / "contributed")
    if contrib_path.exists() or contrib_path.is_symlink():
        _refuse_symlink(contrib_path)
        read_table(contrib_path, "assertions")

    return {
        "out_root": str(root),
        "current_release": current_manifest["release"],
        "releases": sorted(verified_releases),
        "current": current_manifest,
    }


def import_open_targets_quarterly(
    *,
    out_root: str | Path,
    release: str | None = None,
    raw_dirs: Sequence[str | Path] | None = None,
    manifest_path: str | Path | None = None,
    contributed: Sequence[str | Path] | None = None,
    combine: Sequence[str] | None = None,
    disallowed_sources: Iterable[str] | None = None,
    include_restricted_sources: bool = False,
    chembl_to_chebi: Mapping[str, str] | str | Path | None = None,
    registry: Any | None = None,
    licence_table: str | Path = LICENCE_TABLE,
    force: bool = False,
) -> dict[str, Any]:
    """Import one or more Open Targets disease slices as a repeatable, layered quarterly release."""
    root = Path(out_root)
    _refuse_symlink_ancestors(root)
    if root.exists() and not root.is_dir():
        raise ValueError(f"out_root must be a directory, got file {root}")

    if manifest_path is not None and raw_dirs:
        raise ValueError("pass either manifest_path or raw_dirs, not both")
    if manifest_path is None and not raw_dirs:
        raise ValueError("pass either manifest_path or at least one raw_dir")

    manifest_data = load_quarterly_manifest(manifest_path) if manifest_path is not None else None
    if manifest_data is not None:
        disease_specs = manifest_data["diseases"]
        eff_contributed = list(manifest_data["contributed"]) + [Path(p) for p in (contributed or ())]
        eff_combine = list(combine) if combine is not None else manifest_data["combine"]
        eff_disallowed = list(manifest_data["disallowed_sources"]) + [str(s) for s in (disallowed_sources or ())]
        eff_include_restricted = bool(include_restricted_sources or manifest_data["include_restricted_sources"])
        eff_crosswalk = chembl_to_chebi if chembl_to_chebi is not None else manifest_data["chembl_crosswalk"]
        manifest_rel = manifest_data["release"]
    else:
        disease_specs = [{"raw_dir": Path(d), "disease_id": None} for d in (raw_dirs or ())]
        eff_contributed = [Path(p) for p in (contributed or ())]
        eff_combine = list(combine) if combine is not None else None
        eff_disallowed = [str(s) for s in (disallowed_sources or ())]
        eff_include_restricted = bool(include_restricted_sources)
        eff_crosswalk = chembl_to_chebi
        manifest_rel = None

    explicit_rel = validate_quarterly_release(release) if release is not None else None
    if explicit_rel is not None and manifest_rel is not None and not releases_equivalent(explicit_rel, manifest_rel):
        raise ValueError(f"release mismatch: --release {explicit_rel!r} != manifest release {manifest_rel!r}")
    chosen_rel = explicit_rel or manifest_rel

    if eff_combine is not None:
        bad_layers = sorted(set(eff_combine) - set(LAYERS))
        if bad_layers:
            raise ValueError(f"unknown layers in combine: {bad_layers}")

    crosswalk_sha256: str | None = None
    if isinstance(eff_crosswalk, (str, Path)):
        cw_path = Path(eff_crosswalk)
        _refuse_symlink(cw_path, "chembl_crosswalk")
        crosswalk_sha256 = _sha256_bytes(read_regular_file(cw_path))
        resolved_crosswalk: Any = load_chembl_to_chebi_crosswalk(cw_path)
    else:
        resolved_crosswalk = eff_crosswalk

    verified_slices: list[tuple[str, Path, dict[str, Any]]] = []
    seen_diseases: set[str] = set()
    raw_releases: set[str] = set()
    for spec in disease_specs:
        rdir = spec["raw_dir"]
        raw_manifest = _verify_raw_slice_dir(rdir, expected_disease_id=spec["disease_id"])
        norm_did = normalise_curie(raw_manifest["disease_id"])
        assert norm_did is not None
        if norm_did in seen_diseases:
            raise ValueError(f"duplicate disease {norm_did!r} in quarterly import inputs")
        seen_diseases.add(norm_did)
        raw_rel = raw_manifest["release"]
        validate_quarterly_release(raw_rel)
        raw_releases.add(raw_rel)
        if chosen_rel is not None and not releases_equivalent(chosen_rel, raw_rel):
            raise ValueError(
                f"{rdir}: raw slice release {raw_rel!r} does not match requested quarterly release {chosen_rel!r}"
            )
        verified_slices.append((norm_did, rdir, raw_manifest))

    if chosen_rel is None:
        if len(raw_releases) != 1:
            raise ValueError(f"raw slices mix releases {sorted(raw_releases)}; pass explicit --release")
        chosen_rel = next(iter(raw_releases))

    lic_table = load_licence_table(licence_table)
    if eff_disallowed:
        lic_lower = {k.lower() for k in lic_table}
        extra_sources: set[str] = set()
        if any(not isinstance(s, str) or not s.strip() or s.strip().lower() not in lic_lower for s in eff_disallowed):
            for _, rdir, _ in verified_slices:
                _, by_kind = _load_raw(rdir)
                extra_sources.update(_collect_raw_slice_sources(by_kind))
        explicit_disallowed_lower = validate_disallowed_sources(eff_disallowed, lic_table, extra_sources=extra_sources)
    else:
        explicit_disallowed_lower = set()
    default_restricted_lower = (
        set()
        if eff_include_restricted
        else (restricted_sources_from_licence_table(lic_table) - explicit_disallowed_lower)
    )

    imported_at = _resolve_deterministic_imported_at(verified_slices)

    root.mkdir(parents=True, exist_ok=True)
    releases_dir = root / "releases"
    current_dir = root / "current"
    contrib_dir = root / "contributed"
    for d in (releases_dir, current_dir, contrib_dir):
        _refuse_symlink(d)
    persisted_contrib = contrib_dir / "contributed_assertions.parquet"
    if persisted_contrib.exists() or persisted_contrib.is_symlink():
        _refuse_symlink(persisted_contrib)
    target_rel = _resolve_canonical_release_tag(releases_dir, chosen_rel)
    if current_dir.exists() or current_dir.is_symlink():
        _refuse_symlink(current_dir, f"current dir {current_dir}")
        if (current_dir / "release_manifest.json").is_file():
            cur_manifest_pre = verify_quarterly_release_dir(current_dir)
            cur_rel = cur_manifest_pre["release"]
            if quarterly_release_sort_key(target_rel) < quarterly_release_sort_key(cur_rel):
                raise ValueError(
                    f"cannot import older release {target_rel!r} over newer current release {cur_rel!r}"
                )

    stage_root = Path(tempfile.mkdtemp(prefix=f".quarterly.stage.{os.getpid()}.", dir=root))
    try:
        per_disease_dir = stage_root / "per_disease"
        per_disease_dir.mkdir()
        pkg_dir = stage_root / "pkg"
        tables_dir = pkg_dir / "tables"
        tables_dir.mkdir(parents=True)
        views_dir = pkg_dir / "views"

        per_disease_summaries: dict[str, Any] = {}
        assertion_tables: list[pa.Table] = []
        evidence_tables: list[pa.Table] = []
        level_tables: list[pa.Table] = []
        all_exclusions: list[dict[str, Any]] = []
        drug_mapping_merged: dict[str, str] = {}
        unmapped_drugs: set[str] = set()
        seen_drugs: set[str] = set()
        disallowed_source_counts: collections.Counter[str] = collections.Counter()
        restricted_source_counts: collections.Counter[str] = collections.Counter()

        for disease_curie, rdir, _raw_manifest in sorted(verified_slices, key=lambda x: x[0]):
            folder_name = disease_curie.replace(":", "_", 1)
            dtables = per_disease_dir / folder_name
            dsum = build_open_targets_tables(
                rdir,
                dtables,
                licence_table=licence_table,
                registry=registry,
                chembl_to_chebi=resolved_crosswalk,
                disallowed_sources=eff_disallowed,
                include_restricted_sources=eff_include_restricted,
                release_override=target_rel,
            )
            per_disease_summaries[disease_curie] = dsum
            assertion_tables.append(read_table(dtables / "assertions.parquet", "assertions"))
            evidence_tables.append(read_table(dtables / "evidence.parquet", "evidence"))
            level_tables.append(read_table(dtables / "levels.parquet", "levels"))

            for chembl_id, chebi_id in dsum.get("drug_id_mapping", {}).items():
                prev = drug_mapping_merged.get(chembl_id)
                if prev is not None and prev != chebi_id:
                    raise ValueError(f"conflicting ChEMBL->ChEBI mapping for {chembl_id}: {prev!r} vs {chebi_id!r}")
                drug_mapping_merged[chembl_id] = chebi_id
            for src, cnt in dsum.get("excluded_disallowed_sources", {}).items():
                disallowed_source_counts[src] += int(cnt)
            for src, cnt in dsum.get("excluded_restricted_sources", {}).items():
                restricted_source_counts[src] += int(cnt)
            for ex in dsum.get("exclusions", []):
                all_exclusions.append({
                    "table": ex["table"],
                    "source": ex.get("source") or "open_targets",
                    "licence_layer": "excluded",
                    "reason": ex["reason"],
                    "count": int(ex["count"]),
                    "examples": list(ex["examples"]),
                })

        merged_assertions, dedup_a = _merge_tables_by_id(assertion_tables, "assertions")
        merged_evidence, dedup_e = _merge_tables_by_id(evidence_tables, "evidence")
        merged_levels, dedup_l = _merge_tables_by_id(level_tables, "levels")

        surviving_mapped_pairs: set[tuple[str, str]] = set()
        for row in merged_assertions.to_pylist():
            if row["subject_type"] == "drug":
                sid = row["subject_id"]
                seen_drugs.add(sid)
                if row["source_detail"] is not None:
                    detail = json.loads(row["source_detail"])
                    src_id = detail.get("source_id") if isinstance(detail, dict) else None
                    if isinstance(src_id, str) and src_id and drug_mapping_merged.get(src_id) == sid:
                        surviving_mapped_pairs.add((src_id, sid))
        drug_mapping_merged = {
            chembl_id: chebi_id
            for chembl_id, chebi_id in drug_mapping_merged.items()
            if (chembl_id, chebi_id) in surviving_mapped_pairs
        }
        mapped_drugs = seen_drugs & set(drug_mapping_merged.values())
        unmapped_drugs = seen_drugs - mapped_drugs

        write_table(merged_assertions, tables_dir / "assertions.parquet", "assertions")
        write_table(merged_evidence, tables_dir / "evidence.parquet", "evidence")
        write_table(merged_levels, tables_dir / "levels.parquet", "levels")

        merged_contrib, n_contrib = _merge_contributed_tables(
            persisted_contrib if persisted_contrib.exists() else None,
            eff_contributed,
        )
        contrib_stage_path = stage_root / "contributed_assertions.parquet"
        contrib_arg: list[Path] = []
        contributed_ids: list[str] = []
        if merged_contrib is not None:
            write_table(merged_contrib, contrib_stage_path, "assertions")
            contrib_arg = [contrib_stage_path]
            contributed_ids = sorted(merged_contrib.column("assertion_id").to_pylist())

        compile_summary = compile_edge_views(
            tables_dir,
            views_dir,
            contributed=contrib_arg,
            combine=eff_combine,
        )
        expected_view_files = [f"edges_{layer}.sqlite" for layer in LAYERS]
        if eff_combine:
            expected_view_files.append("edges_combined.sqlite")
        verified_views = _verify_sqlite_views(views_dir, expected_view_files)

        non_open_counts: collections.Counter[tuple[str, str, str]] = collections.Counter()
        non_open_examples: dict[tuple[str, str, str], list[str]] = collections.defaultdict(list)
        for row in merged_assertions.to_pylist():
            layer = row["licence_layer"]
            if layer != "open_core":
                key = ("edges_open_core", row["original_source"], layer)
                non_open_counts[key] += 1
                if len(non_open_examples[key]) < 10:
                    non_open_examples[key].append(row["assertion_id"])
        for row in merged_levels.to_pylist():
            layer = row["licence_layer"]
            if layer != "open_core":
                key = ("levels_open_core", row["original_source"], layer)
                non_open_counts[key] += 1
                if len(non_open_examples[key]) < 10:
                    non_open_examples[key].append(row["level_id"])
        for (tbl, src, layer), cnt in sorted(non_open_counts.items()):
            all_exclusions.append({
                "table": tbl,
                "source": src,
                "licence_layer": layer,
                "reason": f"excluded from open_core view (licence_layer={layer})",
                "count": cnt,
                "examples": non_open_examples[(tbl, src, layer)],
            })

        ex_buf = io.StringIO()
        writer = csv.writer(ex_buf)
        writer.writerow(EXCL_HEADERS)
        for ex in all_exclusions:
            writer.writerow([
                ex["table"],
                ex["source"],
                ex["licence_layer"],
                ex["reason"],
                ex["count"],
                "; ".join(ex["examples"]),
            ])
        excl_bytes = ex_buf.getvalue().encode("utf-8")
        (pkg_dir / "exclusions.csv").write_bytes(excl_bytes)
        (tables_dir / "exclusions.csv").write_bytes(excl_bytes)

        rows_by_layer = {
            "assertions": dict(collections.Counter(merged_assertions.column("licence_layer").to_pylist())),
            "evidence": dict(collections.Counter(merged_evidence.column("licence_layer").to_pylist())),
            "levels": dict(collections.Counter(merged_levels.column("licence_layer").to_pylist())),
        }
        tables_summary = {
            "release": target_rel,
            "diseases": sorted(seen_diseases),
            "rows": {
                "assertions": merged_assertions.num_rows,
                "evidence": merged_evidence.num_rows,
                "levels": merged_levels.num_rows,
            },
            "deduplicated_shared_rows": {"assertions": dedup_a, "evidence": dedup_e, "levels": dedup_l},
            "rows_by_layer": rows_by_layer,
            "drugs_total": len(seen_drugs),
            "drugs_mapped_to_chebi": len(mapped_drugs),
            "drugs_unmapped_kept_as_chembl": len(unmapped_drugs),
            "drug_id_mapping": {k: drug_mapping_merged[k] for k in sorted(drug_mapping_merged)},
            "include_restricted_sources": eff_include_restricted,
            "restricted_sources_excluded_by_default": sorted(default_restricted_lower),
            "excluded_restricted_sources": {k: restricted_source_counts[k] for k in sorted(restricted_source_counts)},
            "excluded_disallowed_sources": {k: disallowed_source_counts[k] for k in sorted(disallowed_source_counts)},
            "exclusions": all_exclusions,
        }
        (tables_dir / "build_summary.json").write_text(
            json.dumps(tables_summary, indent=2) + "\n", encoding="utf-8"
        )

        sha_map = _collect_dir_sha256(pkg_dir)
        manifest_out: dict[str, Any] = {
            "format": QUARTERLY_FORMAT,
            "release": target_rel,
            "raw_releases": sorted(raw_releases),
            "diseases": sorted(seen_diseases),
            "layers": list(LAYERS),
            "combined_layers": eff_combine,
            "disallowed_sources": sorted({s.lower() for s in eff_disallowed}),
            "include_restricted_sources": eff_include_restricted,
            "restricted_sources_excluded_by_default": sorted(default_restricted_lower),
            "chembl_crosswalk_sha256": crosswalk_sha256,
            "n_assertions_imported": merged_assertions.num_rows,
            "n_assertions_contributed": n_contrib,
            "n_evidence": merged_evidence.num_rows,
            "n_levels": merged_levels.num_rows,
            "drugs_total": len(seen_drugs),
            "drugs_mapped_to_chebi": len(mapped_drugs),
            "drugs_unmapped_kept_as_chembl": len(unmapped_drugs),
            "drug_id_mapping": {k: drug_mapping_merged[k] for k in sorted(drug_mapping_merged)},
            "rows_by_layer": rows_by_layer,
            "excluded_restricted_sources": {k: restricted_source_counts[k] for k in sorted(restricted_source_counts)},
            "excluded_disallowed_sources": {k: disallowed_source_counts[k] for k in sorted(disallowed_source_counts)},
            "exclusions": all_exclusions,
            "contributed_assertion_ids": contributed_ids,
            "views": verified_views,
            "files": sorted(sha_map),
            "sha256": sha_map,
            "imported_at": imported_at,
        }
        (pkg_dir / "release_manifest.json").write_text(
            json.dumps(manifest_out, indent=2) + "\n", encoding="utf-8"
        )

        target_release_dir = releases_dir / target_rel
        _refuse_symlink(target_release_dir)
        if target_release_dir.exists():
            existing_manifest = verify_quarterly_release_dir(target_release_dir)
            current_ok = False
            if current_dir.exists() or current_dir.is_symlink():
                _refuse_symlink(current_dir)
                if (current_dir / "release_manifest.json").is_file():
                    cur_manifest = verify_quarterly_release_dir(current_dir)
                    current_ok = _content_signature(cur_manifest) == _content_signature(manifest_out)
            if _content_signature(existing_manifest) == _content_signature(manifest_out) and current_ok:
                return {
                    **existing_manifest,
                    "status": "unchanged",
                    "changed": False,
                    "out_root": str(root),
                    "release_dir": str(target_release_dir),
                    "current_dir": str(current_dir),
                    "views_dir": str(current_dir / "views"),
                    "tables_dir": str(current_dir / "tables"),
                }
            if not force:
                raise FileExistsError(
                    f"release {target_rel!r} already exists at {target_release_dir} with different content; pass --force to replace"
                )

        if merged_contrib is not None:
            contrib_dir.mkdir(parents=True, exist_ok=True)
            _write_bytes_atomic(persisted_contrib, contrib_stage_path.read_bytes())

        current_stage = stage_root / "current_pkg"
        shutil.copytree(pkg_dir, current_stage)
        _swap_dir_atomic(pkg_dir, target_release_dir)
        _swap_dir_atomic(current_stage, current_dir)

        history_path = root / "quarterly_history.json"
        _refuse_symlink(history_path)
        history: list[dict[str, Any]] = []
        if history_path.is_file():
            loaded_hist = json.loads(read_regular_file(history_path).decode("utf-8"), parse_constant=_reject_nonfinite)
            if not isinstance(loaded_hist, list):
                raise ValueError(f"{history_path} must be a JSON list")
            history = loaded_hist
        history.append({
            "release": target_rel,
            "diseases": sorted(seen_diseases),
            "n_assertions_imported": merged_assertions.num_rows,
            "n_assertions_contributed": n_contrib,
            "drugs_mapped_to_chebi": len(mapped_drugs),
            "drugs_unmapped_kept_as_chembl": len(unmapped_drugs),
            "imported_at": manifest_out["imported_at"],
        })
        _write_json_atomic(history_path, history)

        verify_quarterly_release_root(root)
        return {
            **manifest_out,
            "status": "updated" if force else "imported",
            "changed": True,
            "out_root": str(root),
            "release_dir": str(target_release_dir),
            "current_dir": str(current_dir),
            "views_dir": str(current_dir / "views"),
            "tables_dir": str(current_dir / "tables"),
            "compile_summary": compile_summary,
        }
    finally:
        if stage_root.exists():
            shutil.rmtree(stage_root)
