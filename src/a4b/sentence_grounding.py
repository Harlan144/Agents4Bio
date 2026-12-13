"""Sentence-ID grounding and expansion helper (`a4b ground-claims`, KAN-321).

Expands draft ``sentence_ids`` / ``sentence_id`` / ``[S42]`` references against
``<text_cache>/<PMCID>.sentences.tsv`` (or ``prep-paper`` ``sentences.tsv``):
- ``open_access_reuse``: resolves to exact verbatim ``quote`` (joined with a single
  space, stripping disallowed Unicode ``Cf`` characters, failing if > 2000 chars).
- ``free_to_read_no_reuse`` / ``closed_access``: expands single sentence IDs to
  exact ``sentence_sha256`` (zero verbatim paper text stored) and validates the
  contributor-supplied ``short_anchor`` (<= 8 words, present in the referenced
  sentence, never invented silently).
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any

import yaml

from a4b._common import read_regular_file
from a4b.charset import is_forbidden_char, strip_format_chars
from a4b.grounding import (
    MAX_ANCHOR_WORDS,
    _ignoring_format_chars,
    canonicalize_sentence,
    normalize_text,
)
from a4b.paper_check_v02 import (
    CLOSED_ACCESS,
    EMPTY_SENTENCE_SHA256,
    FREE_TO_READ_NO_REUSE,
    MAX_ENTRY_FILE_BYTES,
    OPEN_ACCESS,
)
from a4b.paper_text import (
    SENTENCES_TSV_HEADER,
    PaperTextError,
    _validate_outside_git_tree,
    default_cache_dir,
    sentences_path,
)
from a4b.yaml_bounds import StrictBoundedSafeLoader

MAX_SENTENCES_TSV_BYTES = 50_000_000
MAX_GROUNDED_QUOTE_CHARS = 2000
VALID_ACCESS_STATUSES = frozenset({OPEN_ACCESS, FREE_TO_READ_NO_REUSE, CLOSED_ACCESS})

_PMCID_RE = re.compile(r"^PMC[0-9]+$", re.ASCII)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SENTENCE_ID_STR_RE = re.compile(r"^\[?[Ss]([0-9]+)\]?$")
_BRACKET_QUOTE_RE = re.compile(
    r"^(?:\[\s*[Ss][+-]?[0-9]+(?:\s*[,;]\s*(?:[Ss]?[+-]?[0-9]+))*\s*\]\s*)+$"
)
_BRACKET_BLOCK_RE = re.compile(r"\[([^\]]+)\]")
_BRACKET_TOKEN_RE = re.compile(r"^[Ss]?([+-]?[0-9]+)$")


class SentenceGroundingError(ValueError):
    """Raised when sentence-ID grounding fails validation or safety checks."""


class _NoAliasSafeDumper(yaml.SafeDumper):
    """SafeDumper that never emits YAML anchors or aliases."""

    def ignore_aliases(self, data: Any) -> bool:
        return True


@dataclass(frozen=True)
class SentenceRow:
    """One parsed 1-based row from ``<PMCID>.sentences.tsv``."""

    index: int
    short_anchor: str
    sentence_sha256: str
    text: str


def _read_yaml_mapping(path: Path, label: str) -> dict[str, Any]:
    try:
        raw = read_regular_file(
            path,
            max_bytes=MAX_ENTRY_FILE_BYTES,
            label=label,
            symlink_error=lambda: SentenceGroundingError(f"{label}: refusing symbolic link {path}"),
            non_regular_error=lambda st: SentenceGroundingError(
                f"{label}: {path} is a folder, not a regular file"
                if stat.S_ISDIR(st.st_mode)
                else f"{label}: {path} is not a regular file"
            ),
            size_error=lambda _sz: SentenceGroundingError(
                f"{label}: {path} exceeds {MAX_ENTRY_FILE_BYTES} bytes"
            ),
        )
    except FileNotFoundError as exc:
        raise SentenceGroundingError(f"{label}: file not found: {path}") from exc
    except SentenceGroundingError:
        raise
    except (OSError, ValueError) as exc:
        raise SentenceGroundingError(f"{label}: cannot read {path}: {exc}") from exc

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SentenceGroundingError(f"{label}: invalid UTF-8 at byte {exc.start}: {exc.reason}") from exc

    try:
        doc = yaml.load(text, Loader=StrictBoundedSafeLoader)
    except yaml.YAMLError as exc:
        raise SentenceGroundingError(f"{label}: invalid YAML: {exc}") from exc

    if not isinstance(doc, dict):
        raise SentenceGroundingError(f"{label}: top-level YAML value must be a mapping")
    return doc


def _resolve_tsv_path(
    pmcid: Any,
    *,
    text_cache: str | Path | None,
    sentences_file: str | Path | None,
) -> Path:
    if sentences_file is not None and text_cache is not None:
        raise SentenceGroundingError("specify either text_cache or sentences_file, not both")

    if sentences_file is not None:
        raw_path = os.fspath(sentences_file)
        if not raw_path.strip():
            raise SentenceGroundingError("sentences TSV path must not be empty")
        target = Path(os.path.expanduser(raw_path))
    else:
        cache = text_cache if text_cache is not None else default_cache_dir()
        if cache is None:
            raise SentenceGroundingError(
                "no sentences TSV path specified; pass --text-cache, --sentences, or set A4B_TEXT_CACHE"
            )
        if not isinstance(pmcid, str) or not _PMCID_RE.fullmatch(pmcid):
            raise SentenceGroundingError(
                f"paper.yaml must state a valid pmcid (PMC followed by ASCII digits), got {pmcid!r}"
            )
        try:
            _validate_outside_git_tree(cache, what="the text cache", is_dir=True)
        except PaperTextError as exc:
            raise SentenceGroundingError(str(exc)) from exc
        target = sentences_path(pmcid, Path(os.path.expanduser(os.fspath(cache))))

    try:
        _validate_outside_git_tree(target, what="the sentences TSV path", is_dir=False)
    except PaperTextError as exc:
        raise SentenceGroundingError(str(exc)) from exc
    return target


def load_sentences_tsv(tsv_path: str | Path) -> dict[int, SentenceRow]:
    """Read and validate a 1-based ``sentences.tsv`` outside any git working tree."""
    target = Path(tsv_path)
    try:
        _validate_outside_git_tree(target, what="the sentences TSV path", is_dir=False)
    except PaperTextError as exc:
        raise SentenceGroundingError(str(exc)) from exc

    try:
        raw = read_regular_file(
            target,
            max_bytes=MAX_SENTENCES_TSV_BYTES,
            label="sentences TSV",
            symlink_error=lambda: SentenceGroundingError(f"sentences TSV is a symbolic link; refused: {target}"),
            non_regular_error=lambda st: SentenceGroundingError(
                f"sentences TSV is a folder, not a file: {target}"
                if stat.S_ISDIR(st.st_mode)
                else f"sentences TSV is not a regular file; refused: {target}"
            ),
            size_error=lambda _sz: SentenceGroundingError(
                f"sentences TSV exceeds maximum size of {MAX_SENTENCES_TSV_BYTES} bytes: {target}"
            ),
        )
    except FileNotFoundError as exc:
        raise SentenceGroundingError(f"sentences TSV not found: {target}") from exc
    except SentenceGroundingError:
        raise
    except (OSError, ValueError) as exc:
        raise SentenceGroundingError(f"cannot read sentences TSV {target}: {exc}") from exc

    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SentenceGroundingError(f"sentences TSV is not valid UTF-8 (byte {exc.start}): {exc.reason}") from exc

    if not content:
        raise SentenceGroundingError(f"malformed sentences TSV {target}: file is empty")
    lines = content[:-1].split("\n") if content.endswith("\n") else content.split("\n")
    if lines and lines[0].endswith("\r"):
        raise SentenceGroundingError(f"malformed sentences TSV {target}: CRLF line endings are not valid")
    if lines[0] != SENTENCES_TSV_HEADER:
        raise SentenceGroundingError(
            f"malformed sentences TSV {target}: expected header {SENTENCES_TSV_HEADER!r}, got {lines[0]!r}"
        )
    if len(lines) < 2:
        raise SentenceGroundingError(f"malformed sentences TSV {target}: no sentence rows")

    rows: dict[int, SentenceRow] = {}
    for line_no, line in enumerate(lines[1:], start=2):
        if not line:
            raise SentenceGroundingError(f"malformed sentences TSV {target}: blank line at line {line_no}")
        cols = line.split("\t")
        if len(cols) != 4:
            raise SentenceGroundingError(
                f"malformed sentences TSV {target}: line {line_no} has {len(cols)} tab-separated columns (expected 4)"
            )
        idx_str, anchor_str, sha_str, sent_str = cols
        if not (idx_str.isascii() and idx_str.isdigit()):
            raise SentenceGroundingError(
                f"malformed sentences TSV {target}: invalid sentence_index {idx_str!r} on line {line_no}"
            )
        idx = int(idx_str)
        if idx < 1:
            raise SentenceGroundingError(
                f"malformed sentences TSV {target}: sentence_index {idx} on line {line_no} must be >= 1"
            )
        if idx in rows:
            raise SentenceGroundingError(
                f"malformed sentences TSV {target}: duplicate sentence_index {idx} on line {line_no}"
            )
        if not _SHA256_RE.fullmatch(sha_str) or sha_str == EMPTY_SENTENCE_SHA256:
            raise SentenceGroundingError(
                f"malformed sentences TSV {target}: invalid sentence_sha256 on line {line_no}"
            )
        if not sent_str.strip():
            raise SentenceGroundingError(
                f"malformed sentences TSV {target}: empty sentence text on line {line_no}"
            )
        rows[idx] = SentenceRow(
            index=idx,
            short_anchor=anchor_str,
            sentence_sha256=sha_str,
            text=sent_str,
        )
    return rows


def _parse_sentence_id_value(value: Any, *, field_name: str, where: str) -> int:
    if isinstance(value, bool):
        raise SentenceGroundingError(f"{where}: {field_name} contains boolean {value!r}; expected integer >= 1")
    if isinstance(value, int):
        if value < 1:
            raise SentenceGroundingError(f"{where}: {field_name} has out-of-range sentence ID {value} (must be >= 1)")
        return value
    if isinstance(value, str):
        match = _SENTENCE_ID_STR_RE.fullmatch(value.strip())
        if match:
            sid = int(match.group(1))
            if sid < 1:
                raise SentenceGroundingError(f"{where}: {field_name} has out-of-range sentence ID {sid} (must be >= 1)")
            return sid
    raise SentenceGroundingError(f"{where}: {field_name} contains invalid sentence ID {value!r}")


def _parse_bracket_quote_refs(quote_val: str, *, where: str) -> list[int] | None:
    stripped = quote_val.strip()
    if not stripped or not _BRACKET_QUOTE_RE.fullmatch(stripped):
        return None
    ids: list[int] = []
    for block in _BRACKET_BLOCK_RE.findall(stripped):
        for raw_tok in re.split(r"[,;]", block):
            tok = raw_tok.strip()
            match = _BRACKET_TOKEN_RE.fullmatch(tok)
            if not match:
                raise SentenceGroundingError(f"{where}: malformed sentence-ID reference {quote_val!r}")
            sid = int(match.group(1))
            if sid < 1:
                raise SentenceGroundingError(
                    f"{where}: quote {quote_val!r} contains out-of-range sentence ID {sid} (must be >= 1)"
                )
            ids.append(sid)
    return ids


def _extract_target_ids(record: dict[str, Any], *, where: str, rows: dict[int, SentenceRow]) -> tuple[list[int] | None, bool]:
    has_ids = "sentence_ids" in record
    has_id = "sentence_id" in record
    if has_ids and has_id:
        raise SentenceGroundingError(f"{where}: specify either sentence_ids or sentence_id, not both")

    explicit_ids: list[int] | None = None
    if has_ids:
        raw_ids = record["sentence_ids"]
        if not isinstance(raw_ids, list) or not raw_ids:
            raise SentenceGroundingError(f"{where}: sentence_ids must be a non-empty list of sentence IDs")
        explicit_ids = [_parse_sentence_id_value(item, field_name="sentence_ids", where=where) for item in raw_ids]
    elif has_id:
        explicit_ids = [_parse_sentence_id_value(record["sentence_id"], field_name="sentence_id", where=where)]

    quote_was_placeholder = False
    bracket_ids: list[int] | None = None
    if "quote" in record and record["quote"] is not None:
        if not isinstance(record["quote"], str):
            raise SentenceGroundingError(f"{where}: quote must be a string")
        bracket_ids = _parse_bracket_quote_refs(record["quote"], where=where)
        if bracket_ids is not None:
            quote_was_placeholder = True

    if explicit_ids is not None and bracket_ids is not None and explicit_ids != bracket_ids:
        raise SentenceGroundingError(
            f"{where}: sentence_ids {explicit_ids} conflict with bracket reference {record['quote']!r} ({bracket_ids})"
        )

    target_ids = explicit_ids if explicit_ids is not None else bracket_ids
    if target_ids is None:
        return None, False

    if len(set(target_ids)) != len(target_ids):
        raise SentenceGroundingError(f"{where}: duplicate sentence ID in {target_ids}")

    max_idx = max(rows)
    for sid in target_ids:
        if sid not in rows:
            raise SentenceGroundingError(
                f"{where}: sentence ID {sid} is out of range (valid sentence IDs: 1..{max_idx})"
            )
    return target_ids, quote_was_placeholder


def _resolve_open_access_record(
    record: dict[str, Any],
    target_ids: list[int],
    *,
    quote_was_placeholder: bool,
    where: str,
    rows: dict[int, SentenceRow],
) -> None:
    if len(target_ids) > 1 and target_ids != list(range(target_ids[0], target_ids[0] + len(target_ids))):
        raise SentenceGroundingError(
            f"{where}: {OPEN_ACCESS} multi-sentence IDs {target_ids} must be contiguous and ascending "
            "(for example [S1, S2, S3]); supply a contiguous span or split disjoint sentences into separate records"
        )
    joined = " ".join(rows[sid].text for sid in target_ids)
    resolved_quote = re.sub(r"\s+", " ", strip_format_chars(joined)).strip()
    if not resolved_quote:
        raise SentenceGroundingError(f"{where}: resolved quote is empty after stripping format characters")
    bad_ch = next((ch for ch in resolved_quote if is_forbidden_char(ch)), None)
    if bad_ch is not None:
        raise SentenceGroundingError(
            f"{where}: resolved quote contains disallowed character U+{ord(bad_ch):04X}"
        )
    if len(resolved_quote) > MAX_GROUNDED_QUOTE_CHARS:
        raise SentenceGroundingError(
            f"{where}: resolved quote length {len(resolved_quote)} exceeds {MAX_GROUNDED_QUOTE_CHARS} characters"
        )

    existing_quote = record.get("quote")
    if isinstance(existing_quote, str) and existing_quote.strip() and not quote_was_placeholder:
        if _ignoring_format_chars(normalize_text(existing_quote)) != _ignoring_format_chars(
            normalize_text(resolved_quote)
        ):
            raise SentenceGroundingError(
                f"{where}: explicit quote conflicts with sentence_ids {target_ids}"
            )

    existing_sha = record.get("sentence_sha256")
    if existing_sha is not None:
        if (
            not isinstance(existing_sha, str)
            or len(target_ids) != 1
            or existing_sha.strip() != rows[target_ids[0]].sentence_sha256
        ):
            raise SentenceGroundingError(
                f"{where}: explicit sentence_sha256 conflicts with sentence_ids {target_ids}"
            )

    record["quote"] = resolved_quote
    record.pop("sentence_ids", None)
    record.pop("sentence_id", None)


def _resolve_non_reuse_record(
    record: dict[str, Any],
    target_ids: list[int],
    *,
    quote_was_placeholder: bool,
    access_status: str,
    where: str,
    rows: dict[int, SentenceRow],
    anchors_by_sha: dict[str, str],
) -> None:
    if len(target_ids) != 1:
        raise SentenceGroundingError(
            f"{where}: {access_status} requires exactly 1 sentence ID per record (got {len(target_ids)})"
        )
    row = rows[target_ids[0]]

    if record.get("quote") is not None and not quote_was_placeholder:
        raise SentenceGroundingError(
            f"{where}: {access_status} does not permit verbatim quote; remove quote and supply short_anchor"
        )

    existing_sha = record.get("sentence_sha256")
    if existing_sha is not None:
        if not isinstance(existing_sha, str) or existing_sha.strip() != row.sentence_sha256:
            raise SentenceGroundingError(
                f"{where}: explicit sentence_sha256 conflicts with sentence ID {row.index}"
            )

    anchor = record.get("short_anchor")
    if not isinstance(anchor, str) or not anchor.strip():
        raise SentenceGroundingError(
            f"{where}: {access_status} requires an explicit non-empty short_anchor (<= {MAX_ANCHOR_WORDS} words)"
        )
    bad_ch = next((ch for ch in anchor if is_forbidden_char(ch)), None)
    if bad_ch is not None:
        raise SentenceGroundingError(
            f"{where}: short_anchor contains disallowed character U+{ord(bad_ch):04X}"
        )
    anchor_clean = anchor.strip()
    words = anchor_clean.split()
    if len(words) > MAX_ANCHOR_WORDS:
        raise SentenceGroundingError(
            f"{where}: short_anchor exceeds {MAX_ANCHOR_WORDS} words (got {len(words)})"
        )

    norm_anchor = _ignoring_format_chars(normalize_text(anchor_clean)).lower()
    norm_sent = _ignoring_format_chars(normalize_text(row.text)).lower()
    canon_anchor = canonicalize_sentence(anchor_clean).lower()
    canon_sent = canonicalize_sentence(row.text).lower()
    if not norm_anchor or (norm_anchor not in norm_sent and canon_anchor not in canon_sent):
        raise SentenceGroundingError(
            f"{where}: short_anchor does not match sentence ID {row.index}"
        )

    norm_anchor_key = normalize_text(anchor_clean).lower()
    prior_anchor = anchors_by_sha.setdefault(row.sentence_sha256, norm_anchor_key)
    if prior_anchor != norm_anchor_key:
        raise SentenceGroundingError(
            f"{where}: records sharing sentence ID {row.index} must use the same short_anchor"
        )

    record["sentence_sha256"] = row.sentence_sha256
    record["short_anchor"] = anchor_clean
    record.pop("quote", None)
    record.pop("sentence_ids", None)
    record.pop("sentence_id", None)


def _assert_no_stray_draft_keys(doc: Any) -> None:
    stack: list[tuple[Any, str]] = [(doc, "$")]
    while stack:
        node, path = stack.pop()
        if isinstance(node, dict):
            for bad_key in ("sentence_ids", "sentence_id"):
                if bad_key in node:
                    raise SentenceGroundingError(
                        f"{path}.{bad_key}: unexpected draft sentence-ID key outside a supported locator or statement"
                    )
            for key, val in reversed(list(node.items())):
                stack.append((val, f"{path}.{key}"))
        elif isinstance(node, list):
            for idx, item in reversed(list(enumerate(node))):
                stack.append((item, f"{path}[{idx}]"))


def _write_yaml_atomic(out_path: Path, doc: dict[str, Any]) -> None:
    if out_path.is_symlink():
        raise SentenceGroundingError(f"refusing to write to symbolic link: {out_path}")
    if out_path.is_dir():
        raise SentenceGroundingError(f"output path is a folder, not a file: {out_path}")
    if out_path.parent.is_symlink():
        raise SentenceGroundingError(f"refusing symbolic link parent folder: {out_path.parent}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = yaml.dump(
        doc,
        Dumper=_NoAliasSafeDumper,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=120,
    )
    fd, tmp_name = tempfile.mkstemp(dir=out_path.parent, prefix=f".{out_path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(rendered)
        os.replace(tmp_name, out_path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def ground_claims(
    paper_dir: str | Path,
    *,
    text_cache: str | Path | None = None,
    sentences_file: str | Path | None = None,
    claims_file: str | Path | None = None,
    out_file: str | Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Expand draft ``sentence_ids`` / ``sentence_id`` / ``[S42]`` references in ``claims.yaml``."""
    entry_dir = Path(paper_dir)
    if not entry_dir.is_dir():
        raise SentenceGroundingError(f"paper folder not found: {entry_dir}")

    paper_doc = _read_yaml_mapping(entry_dir / "paper.yaml", "paper.yaml")
    access_status = paper_doc.get("access_status")
    if access_status not in VALID_ACCESS_STATUSES:
        raise SentenceGroundingError(
            f"paper.yaml: invalid or missing access_status {access_status!r} "
            f"(expected one of {sorted(VALID_ACCESS_STATUSES)})"
        )

    pmcid = paper_doc.get("pmcid")
    tsv_path = _resolve_tsv_path(pmcid, text_cache=text_cache, sentences_file=sentences_file)
    rows = load_sentences_tsv(tsv_path)

    claims_path = Path(claims_file) if claims_file is not None else entry_dir / "claims.yaml"
    out_path = Path(out_file) if out_file is not None else claims_path
    claims_doc = _read_yaml_mapping(claims_path, "claims.yaml")
    raw_claims = claims_doc.get("claims")
    if not isinstance(raw_claims, list):
        raise SentenceGroundingError("claims.yaml: 'claims' must be a list")

    updated = copy.deepcopy(claims_doc)
    grounded_claims = 0
    grounded_statements = 0
    unchanged_records = 0
    anchors_by_sha: dict[str, str] = {}

    def _expand_record(record: dict[str, Any], where: str) -> bool:
        target_ids, quote_was_placeholder = _extract_target_ids(record, where=where, rows=rows)
        if target_ids is None:
            if access_status != OPEN_ACCESS and isinstance(record.get("sentence_sha256"), str):
                sha_key = record["sentence_sha256"].strip()
                anchor_val = record.get("short_anchor")
                if isinstance(anchor_val, str) and anchor_val.strip():
                    anchors_by_sha.setdefault(sha_key, normalize_text(anchor_val).lower())
            return False
        if access_status == OPEN_ACCESS:
            _resolve_open_access_record(
                record,
                target_ids,
                quote_was_placeholder=quote_was_placeholder,
                where=where,
                rows=rows,
            )
        else:
            _resolve_non_reuse_record(
                record,
                target_ids,
                quote_was_placeholder=quote_was_placeholder,
                access_status=access_status,
                where=where,
                rows=rows,
                anchors_by_sha=anchors_by_sha,
            )
        return True

    for idx, claim in enumerate(updated["claims"]):
        if not isinstance(claim, dict):
            raise SentenceGroundingError(f"claims.yaml: $.claims[{idx}] must be a mapping")
        cid = claim.get("claim_id") or f"claims[{idx}]"
        locator = claim.get("locator")
        if locator is None:
            continue
        if not isinstance(locator, dict):
            raise SentenceGroundingError(f"{cid}: locator must be a mapping")
        if _expand_record(locator, f"{cid}.locator"):
            grounded_claims += 1
        else:
            unchanged_records += 1

    discrepancies = updated.get("discrepancies")
    if discrepancies is not None:
        if not isinstance(discrepancies, list):
            raise SentenceGroundingError("claims.yaml: 'discrepancies' must be a list")
        for d_idx, disc in enumerate(discrepancies):
            if not isinstance(disc, dict):
                raise SentenceGroundingError(f"claims.yaml: $.discrepancies[{d_idx}] must be a mapping")
            did = disc.get("discrepancy_id") or f"discrepancies[{d_idx}]"
            statements = disc.get("statements")
            if not isinstance(statements, list):
                raise SentenceGroundingError(f"{did}: statements must be a list")
            for s_idx, stmt in enumerate(statements):
                if not isinstance(stmt, dict):
                    raise SentenceGroundingError(f"{did}.statements[{s_idx}]: must be a mapping")
                if "repository" in stmt or stmt.get("read_from_figure"):
                    stmt_quote = stmt.get("quote")
                    has_bracket_quote = isinstance(stmt_quote, str) and _parse_bracket_quote_refs(
                        stmt_quote, where=f"{did}.statements[{s_idx}]"
                    ) is not None
                    if "sentence_ids" in stmt or "sentence_id" in stmt or has_bracket_quote:
                        raise SentenceGroundingError(
                            f"{did}.statements[{s_idx}]: sentence_ids/sentence_id cannot be used on repository or read_from_figure statements"
                        )
                    unchanged_records += 1
                    continue
                if _expand_record(stmt, f"{did}.statements[{s_idx}]"):
                    grounded_statements += 1
                else:
                    unchanged_records += 1

    _assert_no_stray_draft_keys(updated)
    if not dry_run:
        _write_yaml_atomic(out_path, updated)

    return {
        "paper_id": paper_doc.get("paper_id"),
        "pmcid": pmcid,
        "access_status": access_status,
        "claims_path": str(claims_path),
        "out_path": str(out_path),
        "sentences_tsv": str(tsv_path),
        "dry_run": dry_run,
        "sentence_count": len(rows),
        "grounded_claims": grounded_claims,
        "grounded_discrepancy_statements": grounded_statements,
        "unchanged_records": unchanged_records,
    }
