"""Deterministically build registry/mondo_exact_synonyms.tsv.gz from cached mondo.obo.

Parses native non-obsolete MONDO terms and extracts lower-cased EXACT synonyms
(excluding each term's own canonical name and dropping AMBIGUOUS and NON_HUMAN
typed synonyms while keeping DEPRECATED synonyms).
"""

from __future__ import annotations

import argparse
import collections
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[1]
DEFAULT_OUT = REPO / "registry" / "mondo_exact_synonyms.tsv.gz"
DEFAULT_MANIFEST = REPO / "registry" / "registry_v1_sources.yaml"
DROPPED_EXACT_TYPES = frozenset({"AMBIGUOUS", "NON_HUMAN"})
SYN_RE = re.compile(r'^"((?:[^"\\]|\\.)*)"\s+(\w+)(?:\s+([^\s\[]+))?\s*\[([^\]]*)\]')


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _find_default_obo(repo_root: Path) -> Path:
    candidates = (
        repo_root.parent / "registry_sources" / "raw" / "mondo.obo",
        repo_root.parent.parent / "registry_sources" / "raw" / "mondo.obo",
    )
    for cand in candidates:
        if cand.exists() or cand.is_symlink():
            return cand
    raise FileNotFoundError(
        "Could not locate mondo.obo under ../registry_sources/raw/ or ../../registry_sources/raw/; pass --obo"
    )


def _pinned_mondo_sha256(manifest_path: Path) -> str:
    if manifest_path.is_symlink():
        raise RuntimeError(f"{manifest_path} is a symlink; refusing to read it")
    if not manifest_path.is_file():
        raise FileNotFoundError(f"{manifest_path} is missing")
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    sources = manifest.get("sources") if isinstance(manifest, dict) else None
    if not isinstance(sources, list):
        raise RuntimeError(f"{manifest_path.name} has no sources list")
    for src in sources:
        if isinstance(src, dict) and src.get("key") == "mondo":
            sha = src.get("sha256")
            if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha):
                return sha
            break
    raise RuntimeError(f"{manifest_path.name} has no valid sha256 for source 'mondo'")


def _iter_obo_terms(obo_path: Path):
    stanza: dict[str, list[str]] | None = None
    kind = "header"
    with open(obo_path, "rt", encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip("\n")
            if line.startswith("["):
                if kind == "Term" and stanza:
                    yield stanza
                kind = line.strip("[]")
                stanza = collections.defaultdict(list)
                continue
            if not line or line.startswith("!") or ":" not in line:
                continue
            if kind == "Term" and stanza is not None:
                tag, val = line.split(":", 1)
                stanza[tag].append(val.strip())
        if kind == "Term" and stanza:
            yield stanza


def build_mondo_exact_synonyms(
    obo_path: Path,
    out_path: Path,
    *,
    expected_obo_sha256: str | None = None,
) -> dict[str, Any]:
    """Extract sorted (MONDO ID, lower-cased EXACT synonym) pairs and write deterministic .tsv.gz."""
    if obo_path.is_symlink():
        raise RuntimeError(f"{obo_path} is a symlink; refusing to read it")
    if not obo_path.is_file():
        raise FileNotFoundError(f"{obo_path} is missing")
    obo_sha = sha256_file(obo_path)
    if expected_obo_sha256 is not None and obo_sha != expected_obo_sha256:
        raise RuntimeError(
            f"{obo_path.name} has sha256 {obo_sha}, expected {expected_obo_sha256}"
        )

    pairs: set[tuple[str, str]] = set()
    dropped_by_type: collections.Counter[str] = collections.Counter()
    kept_by_type: collections.Counter[str] = collections.Counter()

    for st in _iter_obo_terms(obo_path):
        tid = st["id"][0]
        if not tid.startswith("MONDO:"):
            continue
        if st.get("is_obsolete", ["false"])[0] == "true":
            continue
        if "name" not in st:
            continue
        name_norm = st["name"][0].strip().lower()
        for raw_syn in st.get("synonym", []):
            m = SYN_RE.match(raw_syn)
            if not m:
                raise RuntimeError(f"{tid}: unparsed OBO synonym line: {raw_syn!r}")
            text, scope, styp = m.group(1).replace('\\"', '"'), m.group(2), m.group(3)
            if scope != "EXACT":
                continue
            if styp in DROPPED_EXACT_TYPES:
                dropped_by_type[styp] += 1
                continue
            syn = text.strip().lower()
            if not syn or syn == name_norm:
                continue
            pairs.add((tid, syn))
            kept_by_type[styp or "UNTYPED"] += 1

    sorted_pairs = sorted(pairs)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=out_path.parent, suffix=".tmp")
    os.close(fd)
    try:
        with open(tmp_name, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
            gz.write(b"id\tsynonym\n")
            for tid, syn in sorted_pairs:
                gz.write(f"{tid}\t{syn}\n".encode("utf-8"))
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, out_path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)

    return {
        "file": out_path.name,
        "sha256": sha256_file(out_path),
        "bytes": out_path.stat().st_size,
        "pairs": len(sorted_pairs),
        "source": "mondo",
        "source_sha256": obo_sha,
        "dropped_types": sorted(DROPPED_EXACT_TYPES),
        "dropped_by_type": dict(sorted(dropped_by_type.items())),
        "kept_by_type": dict(sorted(kept_by_type.items())),
    }


def _update_manifest(manifest_path: Path, summary: dict[str, Any]) -> None:
    if manifest_path.is_symlink():
        raise RuntimeError(f"{manifest_path} is a symlink; refusing to modify it")
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise RuntimeError(f"{manifest_path} did not parse as a YAML mapping")
    manifest["mondo_exact_synonyms"] = {
        "file": summary["file"],
        "sha256": summary["sha256"],
        "bytes": summary["bytes"],
        "pairs": summary["pairs"],
        "builder": "scripts/build_mondo_exact_synonyms.py",
        "source": summary["source"],
        "source_sha256": summary["source_sha256"],
        "dropped_types": summary["dropped_types"],
    }
    manifest_path.write_text(
        yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="Build registry/mondo_exact_synonyms.tsv.gz from mondo.obo.")
    ap.add_argument("--obo", type=Path, default=None, help="Path to mondo.obo (default: cached registry_sources/raw/mondo.obo)")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="Output .tsv.gz path")
    ap.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST, help="Registry manifest YAML")
    ap.add_argument("--skip-obo-sha-check", action="store_true", help="Skip verifying mondo.obo SHA-256 against manifest")
    ap.add_argument("--update-manifest", action="store_true", help="Write mondo_exact_synonyms metadata into manifest")
    args = ap.parse_args()

    obo_path = args.obo if args.obo is not None else _find_default_obo(REPO)
    expected_sha = None if args.skip_obo_sha_check else _pinned_mondo_sha256(args.manifest)
    summary = build_mondo_exact_synonyms(obo_path, args.out, expected_obo_sha256=expected_sha)
    if args.update_manifest:
        _update_manifest(args.manifest, summary)
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
