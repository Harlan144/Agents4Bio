"""Validation and handback-summary helpers for paper `relay.jsonl` files."""

from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import re
import stat
from typing import Any
from urllib.parse import urlparse

from a4b.registry import find_repo_root
from a4b.schema_validator import load_and_validate


UNSUPPORTED_FORMAT_OUTCOME = "UNSUPPORTED_FORMAT_OR_REPO"
FOLDED_OUTCOMES: dict[str, str] = {
    "NEEDS_R_RDS_CONVERTER": UNSUPPORTED_FORMAT_OUTCOME,
}
UNSUPPORTED_REQUIRED_FACTS = ("file_ext", "repo_domain", "sample_url")
FILE_EXT_RE = re.compile(r"^\.[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*$")
REPO_DOMAIN_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
ALLOWED_SAMPLE_URL_SCHEMES = frozenset({"https"})
MAX_RELAY_FILE_BYTES = 1_048_576
MAX_VERIFIED_FACTS_KEYS = 16
MAX_VERIFIED_FACT_EXTRA_CHARS = 256
UNSUPPORTED_FACT_MAX_CHARS: dict[str, int] = {
    "file_ext": 32,
    "repo_domain": 253,
    "sample_url": 512,
}


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _read_regular_utf8(path: Path, what: str) -> str:
    """Read a regular UTF-8 file without following symlinks."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError as exc:
        raise ValueError(f"Missing {what}: {path}") from exc
    except OSError as exc:
        if path.is_symlink():
            raise ValueError(f"Refusing {what} that is a symlink: {path}") from exc
        raise ValueError(f"Cannot open {what} {path}: {exc}") from exc
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise ValueError(f"Refusing {what} that is not a regular file: {path}")
        if os.fstat(fh.fileno()).st_size > MAX_RELAY_FILE_BYTES:
            raise ValueError(f"Refusing {what} exceeding {MAX_RELAY_FILE_BYTES} bytes: {path}")
        raw = fh.read(MAX_RELAY_FILE_BYTES + 1)
    if len(raw) > MAX_RELAY_FILE_BYTES:
        raise ValueError(f"Refusing {what} exceeding {MAX_RELAY_FILE_BYTES} bytes: {path}")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{what} is not valid UTF-8: {exc}") from exc


def _validate_unsupported_facts(vf: Any) -> list[str]:
    """Validate verified_facts fields required for UNSUPPORTED_FORMAT_OR_REPO."""
    if not isinstance(vf, dict):
        return [
            "UNSUPPORTED_FORMAT_OR_REPO requires 'verified_facts' object with "
            "'file_ext', 'repo_domain', and 'sample_url'"
        ]
    errors: list[str] = []
    for key in UNSUPPORTED_REQUIRED_FACTS:
        if key not in vf or vf[key] is None:
            errors.append(f"UNSUPPORTED_FORMAT_OR_REPO missing required verified_facts.{key}")
            continue
        val = vf[key]
        if not isinstance(val, str) or not val.strip():
            errors.append(f"UNSUPPORTED_FORMAT_OR_REPO requires non-empty string verified_facts.{key}")
            continue
        if val != val.strip() or any(ch.isspace() for ch in val):
            errors.append(f"verified_facts.{key} must not contain whitespace: {val!r}")
            continue
        if key == "file_ext":
            if ".." in val or not FILE_EXT_RE.fullmatch(val):
                errors.append(
                    "verified_facts.file_ext must be a dot-prefixed file extension "
                    f"(for example '.rds', '.pzfx', '.mtx.gz'), got {val!r}"
                )
        elif key == "repo_domain":
            if not REPO_DOMAIN_RE.fullmatch(val):
                errors.append(
                    "verified_facts.repo_domain must be a bare domain name without scheme or path "
                    f"(for example 'zenodo.org', 'www.ebi.ac.uk'), got {val!r}"
                )
            elif _is_ip_literal(val):
                errors.append(
                    "verified_facts.repo_domain must be a domain name, not an IP address, "
                    f"got {val!r}"
                )
        elif key == "sample_url":
            parsed = urlparse(val)
            host = parsed.hostname or ""
            if (
                parsed.scheme.lower() not in ALLOWED_SAMPLE_URL_SCHEMES
                or not parsed.netloc
                or parsed.username is not None
                or parsed.password is not None
                or not REPO_DOMAIN_RE.fullmatch(host)
            ):
                errors.append(
                    "verified_facts.sample_url must be a valid https:// URL "
                    f"with a domain host, got {val!r}"
                )
            elif _is_ip_literal(host):
                errors.append(
                    "verified_facts.sample_url must use a domain host, not an IP address, "
                    f"got {val!r}"
                )
            else:
                raw_dom = vf.get("repo_domain")
                if isinstance(raw_dom, str):
                    dom = raw_dom.strip().lower()
                    host_l = host.lower()
                    if REPO_DOMAIN_RE.fullmatch(dom) and not _is_ip_literal(dom):
                        if host_l != dom and not host_l.endswith(f".{dom}"):
                            errors.append(
                                f"verified_facts.sample_url host {host!r} must match or be a subdomain of "
                                f"verified_facts.repo_domain {dom!r}"
                            )
    return errors


def _resolve_schema_root(repo_root: Path | None, start: Path) -> Path:
    if repo_root is not None:
        candidate = Path(repo_root)
        if (candidate / "schema" / "v0.1" / "relay_note.schema.json").is_file():
            return candidate
    return find_repo_root(repo_root or start)


def _validate_verified_facts_bounds(vf: Any) -> list[str]:
    if not isinstance(vf, dict):
        return []
    errors: list[str] = []
    if len(vf) > MAX_VERIFIED_FACTS_KEYS:
        errors.append(
            f"verified_facts has {len(vf)} properties, exceeding maxProperties={MAX_VERIFIED_FACTS_KEYS}"
        )
    for key, val in vf.items():
        if key in UNSUPPORTED_FACT_MAX_CHARS:
            limit = UNSUPPORTED_FACT_MAX_CHARS[key]
            if isinstance(val, str) and len(val) > limit:
                errors.append(f"verified_facts.{key} exceeds maxLength={limit}")
            continue
        if val is not None and not isinstance(val, (str, int, float, bool)):
            errors.append(
                f"verified_facts.{key} must be a scalar (string, number, boolean, or null)"
            )
            continue
        if isinstance(val, str) and len(val) > MAX_VERIFIED_FACT_EXTRA_CHARS:
            errors.append(
                f"verified_facts.{key} exceeds maxLength={MAX_VERIFIED_FACT_EXTRA_CHARS}"
            )
    return errors


def check_relay_note(note: Any, repo_root: Path | None = None) -> list[str]:
    """Validate one parsed relay note against relay_note.schema.json and conditional rules."""
    root = _resolve_schema_root(repo_root, Path(__file__).resolve())
    errors = load_and_validate(note, "relay_note.schema.json", root)
    if not isinstance(note, dict):
        return errors
    if "verified_facts" in note and note["verified_facts"] is not None:
        errors.extend(_validate_verified_facts_bounds(note["verified_facts"]))
    outcome = note.get("outcome")
    if outcome in FOLDED_OUTCOMES:
        errors.append(
            f"outcome {outcome!r} was folded into {FOLDED_OUTCOMES[outcome]!r} "
            "with verified_facts.file_ext"
        )
    elif outcome == UNSUPPORTED_FORMAT_OUTCOME:
        errors.extend(_validate_unsupported_facts(note.get("verified_facts")))
    return errors


def load_relay_file(
    relay_path: str | Path,
    repo_root: Path | None = None,
    *,
    label: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Read and validate every JSONL record in a relay.jsonl file."""
    path = Path(relay_path)
    root = _resolve_schema_root(repo_root, path.resolve())
    tag = label or path.name
    text = _read_regular_utf8(path, tag)
    notes: list[dict[str, Any]] = []
    errors: list[str] = []
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            obj = json.loads(raw_line)
        except (json.JSONDecodeError, RecursionError, ValueError) as exc:
            errors.append(f"{tag}:{lineno}: invalid JSON: {exc}")
            continue
        if not isinstance(obj, dict):
            errors.append(f"{tag}:{lineno}: relay note must be a JSON object")
            continue
        notes.append(obj)
        for err in check_relay_note(obj, repo_root=root):
            errors.append(f"{tag}:{lineno}: {err}")
    if not notes and not errors:
        errors.append(f"{tag}: relay.jsonl contains no relay notes")
    return notes, errors


def find_relay_files(papers_root: str | Path) -> list[Path]:
    """Locate all regular relay.jsonl files under papers_root without following symlinks."""
    root = Path(papers_root)
    if root.is_symlink():
        raise ValueError(f"Refusing symlinked papers root: {root}")
    if not root.is_dir():
        raise ValueError(f"Papers root is not a directory: {root}")
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        here = Path(dirpath)
        for dname in dirnames:
            dpath = here / dname
            if dpath.is_symlink():
                raise ValueError(f"Refusing symlinked directory under {root}: {dpath}")
        if "relay.jsonl" in filenames:
            rpath = here / "relay.jsonl"
            if rpath.is_symlink():
                raise ValueError(f"Refusing symlinked relay.jsonl: {rpath}")
            found.append(rpath)
    return sorted(found, key=lambda p: p.relative_to(root).as_posix())


def _sorted_counts(counts: dict[str, int]) -> dict[str, int]:
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def summarize_relay_handbacks(
    papers_root: str | Path = "papers",
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Validate all relay.jsonl files under papers_root and count blocked papers by extension and domain."""
    root_dir = Path(papers_root)
    relay_files = find_relay_files(root_dir)
    schema_root = _resolve_schema_root(repo_root, root_dir.resolve())

    total_notes = 0
    total_unsupported_notes = 0
    blocked_papers = 0
    ext_counts: dict[str, int] = {}
    domain_counts: dict[str, int] = {}
    all_errors: list[str] = []

    for rpath in relay_files:
        rel = rpath.relative_to(root_dir).as_posix()
        notes, errs = load_relay_file(rpath, repo_root=schema_root, label=rel)
        if errs:
            all_errors.extend(errs)
            continue
        total_notes += len(notes)
        paper_exts: set[str] = set()
        paper_domains: set[str] = set()
        for note in notes:
            if note.get("outcome") != UNSUPPORTED_FORMAT_OUTCOME:
                continue
            total_unsupported_notes += 1
            vf = note["verified_facts"]
            paper_exts.add(vf["file_ext"].lower())
            paper_domains.add(vf["repo_domain"].lower())
        if paper_exts or paper_domains:
            blocked_papers += 1
            for ext in paper_exts:
                ext_counts[ext] = ext_counts.get(ext, 0) + 1
            for dom in paper_domains:
                domain_counts[dom] = domain_counts.get(dom, 0) + 1

    if all_errors:
        raise ValueError("Invalid relay.jsonl handback(s):\n" + "\n".join(all_errors))

    return {
        "papers_root": str(root_dir),
        "n_relay_files": len(relay_files),
        "n_notes": total_notes,
        "n_unsupported_notes": total_unsupported_notes,
        "n_blocked_papers": blocked_papers,
        "by_file_ext": _sorted_counts(ext_counts),
        "by_repo_domain": _sorted_counts(domain_counts),
    }


def format_handback_summary(summary: dict[str, Any]) -> str:
    """Render a human-readable summary of blocked papers by file extension and repository domain."""
    if summary["n_relay_files"] == 0:
        return f"No relay.jsonl handback files found under {summary['papers_root']}."
    lines = [
        f"Relay files scanned: {summary['n_relay_files']} "
        f"({summary['n_notes']} notes, {summary['n_blocked_papers']} blocked papers "
        f"with {UNSUPPORTED_FORMAT_OUTCOME})",
        "Blocked papers by file_ext:",
    ]
    if summary["by_file_ext"]:
        lines.extend(f"  {ext}: {count}" for ext, count in summary["by_file_ext"].items())
    else:
        lines.append("  (none)")
    lines.append("Blocked papers by repo_domain:")
    if summary["by_repo_domain"]:
        lines.extend(f"  {dom}: {count}" for dom, count in summary["by_repo_domain"].items())
    else:
        lines.append("  (none)")
    return "\n".join(lines)
