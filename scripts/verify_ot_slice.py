#!/usr/bin/env python3
"""Verify a stored Open Targets slice directory against its manifest.json SHA-256 checksums.

Stdlib-only so it can run under `python -I` in CI and GitHub Pages builds before installing
project dependencies. Refuses symlinks, missing files, unexpected files, and checksum mismatches.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
from typing import Any

SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9_.-]+\.json$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
REQUIRED_KINDS = ("meta", "associations", "drugs")
SIGNATURE_KEYS = (
    "disease_id",
    "api_url",
    "api_version",
    "release",
    "enable_indirect",
    "top_n",
    "evidence_per_source",
    "max_rows",
    "top_genes",
    "requests",
    "sha256",
)


def _read_regular_file(path: Path) -> bytes:
    """Read a regular file without following symlinks."""
    if path.is_symlink():
        raise ValueError(f"{path} is a symlink; refused")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise ValueError(f"cannot open {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{path} is not a regular file; refused")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            return fh.read()
    finally:
        os.close(fd)


def _validate_manifest(manifest: Any, slice_dir: Path, disease_id: str | None) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise ValueError(f"{slice_dir / 'manifest.json'} must contain a JSON object")
    for key in ("disease_id", "release", "requests", "sha256", "top_genes"):
        if key not in manifest:
            raise ValueError(f"{slice_dir / 'manifest.json'} missing required key {key!r}")
    if disease_id is not None and manifest["disease_id"] != disease_id:
        raise ValueError(
            f"{slice_dir / 'manifest.json'} disease_id is {manifest['disease_id']!r}, expected {disease_id!r}"
        )
    requests = manifest["requests"]
    sha_map = manifest["sha256"]
    top_genes = manifest["top_genes"]
    if not isinstance(requests, list) or not isinstance(sha_map, dict) or not isinstance(top_genes, list):
        raise ValueError(f"{slice_dir / 'manifest.json'} has invalid requests/sha256/top_genes types")

    seen_files: list[str] = []
    seen_kinds: set[str] = set()
    expr_genes: set[str] = set()
    for req in requests:
        if not isinstance(req, dict) or "file" not in req or "kind" not in req:
            raise ValueError(f"{slice_dir / 'manifest.json'} contains malformed request entry {req!r}")
        name = req["file"]
        if (
            not isinstance(name, str)
            or not SAFE_FILENAME_RE.fullmatch(name)
            or name.startswith(".")
            or name == "manifest.json"
        ):
            raise ValueError(f"{slice_dir / 'manifest.json'} names an unsafe file {name!r}")
        if name in seen_files:
            raise ValueError(f"{slice_dir / 'manifest.json'} lists duplicate request file {name!r}")
        seen_files.append(name)
        seen_kinds.add(req["kind"])
        if req["kind"] == "expression":
            gene = (req.get("variables") or {}).get("gene")
            if isinstance(gene, str):
                expr_genes.add(gene)

    for kind in REQUIRED_KINDS:
        if kind not in seen_kinds:
            raise ValueError(f"{slice_dir / 'manifest.json'} has no {kind!r} request")
    missing_expr = [g for g in top_genes if g not in expr_genes]
    if missing_expr:
        raise ValueError(f"{slice_dir / 'manifest.json'} missing expression requests for top genes {missing_expr[:5]}")

    for name, digest in sha_map.items():
        if (
            not isinstance(name, str)
            or not SAFE_FILENAME_RE.fullmatch(name)
            or name.startswith(".")
            or name == "manifest.json"
        ):
            raise ValueError(f"{slice_dir / 'manifest.json'} sha256 names an unsafe file {name!r}")
        if not isinstance(digest, str) or not SHA256_HEX_RE.fullmatch(digest):
            raise ValueError(f"{slice_dir / 'manifest.json'} has invalid sha256 digest for {name!r}")

    req_set = set(seen_files)
    sha_set = set(sha_map)
    if req_set != sha_set:
        only_req = sorted(req_set - sha_set)
        only_sha = sorted(sha_set - req_set)
        raise ValueError(
            f"{slice_dir / 'manifest.json'} requests and sha256 keys differ "
            f"(only_in_requests={only_req[:5]}, only_in_sha256={only_sha[:5]})"
        )
    return manifest


def verify_ot_slice(slice_dir: str | Path, *, disease_id: str | None = None) -> dict[str, Any]:
    """Verify every file in slice_dir matches manifest.json SHA-256 checksums with no missing/extra entries."""
    root = Path(slice_dir)
    if root.is_symlink():
        raise ValueError(f"{root} is a symlink; refused")
    if not root.exists():
        raise FileNotFoundError(f"{root} does not exist")
    if not root.is_dir():
        raise ValueError(f"{root} is not a directory")

    manifest_path = root / "manifest.json"
    if not manifest_path.exists() and not manifest_path.is_symlink():
        raise FileNotFoundError(f"{manifest_path} is missing")
    try:
        manifest_raw = _read_regular_file(manifest_path).decode("utf-8")
        manifest_doc = json.loads(manifest_raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{manifest_path} is not valid UTF-8 JSON: {exc}") from exc

    manifest = _validate_manifest(manifest_doc, root, disease_id)
    expected: dict[str, str] = manifest["sha256"]

    actual_files: set[str] = set()
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.is_symlink():
            raise ValueError(f"{entry} is a symlink; refused")
        if entry.is_dir():
            raise ValueError(f"{entry} is an unexpected subdirectory")
        if entry.name == "manifest.json":
            continue
        actual_files.add(entry.name)

    expected_names = set(expected)
    missing = sorted(expected_names - actual_files)
    if missing:
        raise ValueError(f"{root}: missing {len(missing)} expected file(s): {missing[:10]}")
    extra = sorted(actual_files - expected_names)
    if extra:
        raise ValueError(f"{root}: unexpected extra file(s) not in manifest.json: {extra[:10]}")

    total_bytes = 0
    for name in sorted(expected_names):
        data = _read_regular_file(root / name)
        total_bytes += len(data)
        actual_sha = hashlib.sha256(data).hexdigest()
        if actual_sha != expected[name]:
            raise ValueError(
                f"{root / name}: sha256 mismatch (expected {expected[name]}, got {actual_sha})"
            )

    return {
        "slice_dir": str(root),
        "disease_id": manifest["disease_id"],
        "release": manifest["release"],
        "api_version": manifest.get("api_version"),
        "file_count": len(expected_names),
        "total_bytes": total_bytes,
    }


def _slice_signature(manifest: dict[str, Any]) -> dict[str, Any]:
    return {k: manifest.get(k) for k in SIGNATURE_KEYS}


def sync_ot_slice(src_dir: str | Path, dest_dir: str | Path, *, disease_id: str | None = None) -> dict[str, Any]:
    """Verify a freshly fetched slice and update dest_dir atomically only if content or metadata changed."""
    src = Path(src_dir)
    dest = Path(dest_dir)
    if dest.is_symlink():
        raise ValueError(f"{dest} is a symlink; refused")

    src_summary = verify_ot_slice(src, disease_id=disease_id)
    src_manifest = json.loads(_read_regular_file(src / "manifest.json").decode("utf-8"))

    if dest.exists():
        try:
            verify_ot_slice(dest, disease_id=disease_id)
            dest_manifest = json.loads(_read_regular_file(dest / "manifest.json").decode("utf-8"))
        except (ValueError, FileNotFoundError):
            dest_manifest = None
        if dest_manifest is not None and _slice_signature(src_manifest) == _slice_signature(dest_manifest):
            return {
                **src_summary,
                "slice_dir": str(dest),
                "changed": False,
            }

    dest.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(prefix=f".{dest.name}.stage.", dir=dest.parent))
    backup_dir: Path | None = None
    try:
        recomputed_sha: dict[str, str] = {}
        for name in sorted(src_manifest["sha256"]):
            data = _read_regular_file(src / name)
            (stage_dir / name).write_bytes(data)
            recomputed_sha[name] = hashlib.sha256(data).hexdigest()
        updated_manifest = dict(src_manifest)
        updated_manifest["sha256"] = recomputed_sha
        (stage_dir / "manifest.json").write_text(json.dumps(updated_manifest, indent=1), encoding="utf-8")
        verify_ot_slice(stage_dir, disease_id=disease_id)

        if dest.exists():
            backup_dir = dest.parent / f".{dest.name}.old.{os.getpid()}"
            if backup_dir.exists():
                shutil.rmtree(backup_dir)
            os.rename(dest, backup_dir)
        os.rename(stage_dir, dest)
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir)
    except Exception:
        if backup_dir is not None and backup_dir.exists() and not dest.exists():
            os.rename(backup_dir, dest)
        raise
    finally:
        if stage_dir.exists():
            shutil.rmtree(stage_dir)

    final_summary = verify_ot_slice(dest, disease_id=disease_id)
    return {**final_summary, "changed": True}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("slice_dir", type=Path, help="Stored Open Targets slice directory containing manifest.json")
    ap.add_argument("--disease-id", help="Expected disease_id in manifest.json (e.g. MONDO_0001734)")
    ap.add_argument("--sync-from", type=Path, help="Verify source slice dir and sync to slice_dir if changed")
    ap.add_argument("--github-output", type=Path, help="Append changed and release outputs for GitHub Actions")
    ap.add_argument("--json", action="store_true", help="Print verification summary as JSON")
    args = ap.parse_args(argv)

    try:
        if args.sync_from is not None:
            summary = sync_ot_slice(args.sync_from, args.slice_dir, disease_id=args.disease_id)
        else:
            summary = verify_ot_slice(args.slice_dir, disease_id=args.disease_id)
    except (ValueError, FileNotFoundError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.github_output is not None:
        with args.github_output.open("a", encoding="utf-8") as fh:
            if "changed" in summary:
                fh.write(f"changed={'true' if summary['changed'] else 'false'}\n")
            fh.write(f"release={summary['release']}\n")
            fh.write(f"disease_id={summary['disease_id']}\n")

    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        changed_note = f", changed={summary['changed']}" if "changed" in summary else ""
        print(
            f"OT slice verified: {summary['disease_id']} release {summary['release']} "
            f"({summary['file_count']} files, {summary['total_bytes']} bytes{changed_note})"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
