"""Ontology parsers and identifier crosswalks for KAN-273 Phase 2 backbone importers."""

from __future__ import annotations

import collections
from collections.abc import Iterator, Mapping
import csv
from dataclasses import dataclass
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
from typing import Any

from a4b._common import assert_no_symlink_components, is_forbidden_backbone_filename, write_bytes_new
from a4b._sqlite import sqlite3  # must precede pyarrow
from a4b.imports import normalise_curie

MAX_BACKBONE_INPUT_BYTES = 512 * 1024 * 1024
MAX_BACKBONE_LINE_BYTES = 1024 * 1024

GO_ROOT_TERMS = frozenset({"GO:0005575", "GO:0003674", "GO:0008150"})
BTO_ROOT_TERM = "BTO:0000000"

_GO_ID_RE = re.compile(r"^GO:[0-9]{7}$")
_BTO_ID_RE = re.compile(r"^BTO:[0-9]{7}$")
_UBERON_CL_RE = re.compile(r"^(?:UBERON|CL):[0-9]{7}$")
_ENSG_RE = re.compile(r"^(ENSG[0-9]{11})(?:\.[0-9]+)?$")
_ENSP_RE = re.compile(r"^(ENSP[0-9]{11})(?:\.[0-9]+)?$")
_GTF_ATTR_RE = re.compile(r'(\S+)\s+"([^"]*)"')
_OBO_REL_RE = re.compile(r"^([A-Za-z0-9_:-]+)\s+([A-Za-z][A-Za-z0-9_]*:[0-9]+)")


def hash_regular_file(path: str | Path, *, max_bytes: int | None = MAX_BACKBONE_INPUT_BYTES) -> tuple[str, int]:
    """Compute SHA-256 and byte count of a regular file, refusing symlinks, FIFOs/devices, and oversized files."""
    p = assert_no_symlink_components(path)
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(p, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{p} is not a regular file; refused")
        if max_bytes is not None and st.st_size > max_bytes:
            raise ValueError(f"{p} exceeds maximum size of {max_bytes} bytes")
        h = hashlib.sha256()
        nbytes = 0
        with os.fdopen(fd, "rb", closefd=False) as fh:
            while chunk := fh.read(1 << 20):
                nbytes += len(chunk)
                if max_bytes is not None and nbytes > max_bytes:
                    raise ValueError(f"{p} exceeds maximum size of {max_bytes} bytes")
                h.update(chunk)
        return h.hexdigest(), nbytes
    finally:
        os.close(fd)


def verify_file_sha256(
    path: str | Path,
    expected_sha256: str | None = None,
    *,
    max_bytes: int | None = MAX_BACKBONE_INPUT_BYTES,
) -> tuple[str, int]:
    """Hash a regular file and check `expected_sha256` if provided."""
    digest, nbytes = hash_regular_file(path, max_bytes=max_bytes)
    if expected_sha256 is not None:
        exp = expected_sha256.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", exp):
            raise ValueError(f"expected_sha256 must be 64 hex chars, got {expected_sha256!r}")
        if digest != exp:
            raise ValueError(f"{path}: sha256 mismatch (expected {exp}, got {digest})")
    return digest, nbytes


def _open_regular_binary_stream(
    path: str | Path,
    *,
    max_bytes: int | None = MAX_BACKBONE_INPUT_BYTES,
    allow_forbidden_name: bool = False,
) -> tuple[Any, tuple[Any, ...]]:
    """Open a regular plain or gzip binary stream safely without following symlinks."""
    p = assert_no_symlink_components(path)
    if not allow_forbidden_name and is_forbidden_backbone_filename(p):
        raise ValueError(f"{p}: forbidden backbone filename (textmining/integrated/predictions refused)")
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(p, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{p} is not a regular file; refused")
        if max_bytes is not None and st.st_size > max_bytes:
            raise ValueError(f"{p} exceeds maximum size of {max_bytes} bytes")
        raw_fh = os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise

    magic = raw_fh.peek(2)[:2]
    if magic == b"\x1f\x8b":
        gz = gzip.GzipFile(fileobj=raw_fh, mode="rb")
        return gz, (gz, raw_fh)
    return raw_fh, (raw_fh,)


def open_regular_text_stream(
    path: str | Path,
    *,
    max_bytes: int | None = MAX_BACKBONE_INPUT_BYTES,
    allow_forbidden_name: bool = False,
) -> tuple[io.TextIOWrapper, tuple[Any, ...]]:
    """Open a regular text or gzip file safely without following symlinks."""
    bin_fh, handles = _open_regular_binary_stream(
        path, max_bytes=max_bytes, allow_forbidden_name=allow_forbidden_name
    )
    text_fh = io.TextIOWrapper(bin_fh, encoding="utf-8")
    return text_fh, (text_fh, *handles)


def iter_bounded_lines(
    path: str | Path,
    *,
    max_bytes: int = MAX_BACKBONE_INPUT_BYTES,
    max_line_bytes: int = MAX_BACKBONE_LINE_BYTES,
    allow_forbidden_name: bool = False,
) -> Iterator[str]:
    """Stream lines from a regular plain/gzip file with strict bounded chunked reads."""
    if max_line_bytes <= 0:
        raise ValueError(f"max_line_bytes must be > 0, got {max_line_bytes}")
    bin_fh, handles = _open_regular_binary_stream(
        path, max_bytes=max_bytes, allow_forbidden_name=allow_forbidden_name
    )
    decompressed_bytes = 0
    # Bound decompressed payload to protect against gzip bombs on large compressed inputs.
    max_decompressed = max_bytes * 8
    chunk_size = min(65536, max_line_bytes + 1)
    buf = b""
    try:
        while True:
            chunk = bin_fh.read(chunk_size)
            if not chunk:
                break
            decompressed_bytes += len(chunk)
            if decompressed_bytes > max_decompressed:
                raise ValueError(f"{path}: decompressed content exceeds maximum size of {max_decompressed} bytes")
            buf += chunk
            pos = 0
            while True:
                nl = buf.find(b"\n", pos)
                if nl == -1:
                    if len(buf) - pos > max_line_bytes:
                        raise ValueError(f"{path}: line exceeds maximum length of {max_line_bytes} bytes")
                    buf = buf[pos:]
                    break
                line_end = nl - 1 if (nl > pos and buf[nl - 1 : nl] == b"\r") else nl
                if (nl - pos) > max_line_bytes:
                    raise ValueError(f"{path}: line exceeds maximum length of {max_line_bytes} bytes")
                yield buf[pos:line_end].decode("utf-8")
                pos = nl + 1
        if buf:
            line_bytes = buf[:-1] if buf.endswith(b"\r") else buf
            if len(buf) > max_line_bytes:
                raise ValueError(f"{path}: line exceeds maximum length of {max_line_bytes} bytes")
            yield line_bytes.decode("utf-8")
    finally:
        for h in handles:
            h.close()


def _parse_obo_stanzas(
    path: str | Path,
    *,
    max_bytes: int = MAX_BACKBONE_INPUT_BYTES,
    max_line_bytes: int = MAX_BACKBONE_LINE_BYTES,
) -> tuple[dict[str, list[str]], Iterator[dict[str, list[str]]]]:
    """Parse OBO header and stream `[Term]` stanzas from a regular `.obo`/`.obo.gz` file."""
    lines_iter = iter_bounded_lines(path, max_bytes=max_bytes, max_line_bytes=max_line_bytes)
    header: dict[str, list[str]] = collections.defaultdict(list)
    first_stanza_kind: str | None = None
    for line in lines_iter:
        stripped = line.strip()
        if not stripped or stripped.startswith("!"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            first_stanza_kind = stripped[1:-1]
            break
        if ":" in stripped:
            tag, val = stripped.split(":", 1)
            header[tag.strip()].append(val.strip())

    def _iter_terms() -> Iterator[dict[str, list[str]]]:
        kind = first_stanza_kind
        stanza: dict[str, list[str]] = collections.defaultdict(list)
        for line in lines_iter:
            stripped = line.strip()
            if not stripped or stripped.startswith("!"):
                continue
            if stripped.startswith("[") and stripped.endswith("]"):
                if kind == "Term" and stanza:
                    yield dict(stanza)
                kind = stripped[1:-1]
                stanza = collections.defaultdict(list)
                continue
            if kind == "Term" and ":" in stripped:
                tag, val = stripped.split(":", 1)
                stanza[tag.strip()].append(val.strip())
        if kind == "Term" and stanza:
            yield dict(stanza)

    return dict(header), _iter_terms()


def _strip_obo_comment(val: str) -> str:
    return val.split("!", 1)[0].strip()


def _extract_obo_xref_id(raw_xref: str) -> str:
    parts = _strip_obo_comment(raw_xref).split("{", 1)[0].strip().split()
    if not parts:
        return ""
    token = parts[0]
    return normalise_curie(token) or token


class GoOntology:
    """In-memory GO ontology resolver with alt_id/obsolete handling and ancestor closure."""

    def __init__(
        self,
        *,
        names: Mapping[str, str],
        namespaces: Mapping[str, str],
        alt_ids: Mapping[str, str],
        obsolete_replacements: Mapping[str, list[str]],
        parents_isa: Mapping[str, tuple[str, ...]],
        parents_part_of: Mapping[str, tuple[str, ...]],
        data_version: str | None = None,
    ):
        self._names = dict(names)
        self._namespaces = dict(namespaces)
        self._alt_ids = dict(alt_ids)
        self._obsolete_replacements = {k: list(v) for k, v in obsolete_replacements.items()}
        self._parents_isa = dict(parents_isa)
        self._parents_part_of = dict(parents_part_of)
        self.data_version = data_version
        self._ancestor_cache: dict[tuple[str, bool], frozenset[str]] = {}

    @classmethod
    def from_obo(
        cls,
        path: str | Path,
        *,
        max_bytes: int = MAX_BACKBONE_INPUT_BYTES,
        max_line_bytes: int = MAX_BACKBONE_LINE_BYTES,
    ) -> "GoOntology":
        header, terms = _parse_obo_stanzas(path, max_bytes=max_bytes, max_line_bytes=max_line_bytes)
        names: dict[str, str] = {}
        namespaces: dict[str, str] = {}
        alt_ids: dict[str, str] = {}
        obsolete_replacements: dict[str, list[str]] = {}
        parents_isa: dict[str, tuple[str, ...]] = {}
        parents_part_of: dict[str, tuple[str, ...]] = {}

        for st in terms:
            tid = _strip_obo_comment(st.get("id", [""])[0])
            if not _GO_ID_RE.fullmatch(tid):
                continue
            is_obs = any(_strip_obo_comment(v).lower() == "true" for v in st.get("is_obsolete", []))
            if is_obs:
                reps = [_strip_obo_comment(v) for v in st.get("replaced_by", []) if _GO_ID_RE.fullmatch(_strip_obo_comment(v))]
                obsolete_replacements[tid] = reps
                continue

            if st.get("name"):
                names[tid] = st["name"][0].strip()
            if st.get("namespace"):
                namespaces[tid] = _strip_obo_comment(st["namespace"][0])
            for alt in st.get("alt_id", []):
                alt_clean = _strip_obo_comment(alt)
                if _GO_ID_RE.fullmatch(alt_clean):
                    alt_ids[alt_clean] = tid

            isa = tuple(
                p for p in (_strip_obo_comment(v).split()[0] for v in st.get("is_a", []) if _strip_obo_comment(v))
                if _GO_ID_RE.fullmatch(p)
            )
            part_of: list[str] = []
            for rel in st.get("relationship", []):
                m = _OBO_REL_RE.match(_strip_obo_comment(rel))
                if m and m.group(1) == "part_of" and _GO_ID_RE.fullmatch(m.group(2)):
                    part_of.append(m.group(2))
            if isa:
                parents_isa[tid] = isa
            if part_of:
                parents_part_of[tid] = tuple(part_of)

        version = (header.get("data-version") or [None])[0]
        return cls(
            names=names,
            namespaces=namespaces,
            alt_ids=alt_ids,
            obsolete_replacements=obsolete_replacements,
            parents_isa=parents_isa,
            parents_part_of=parents_part_of,
            data_version=version,
        )

    def resolve_id(self, go_id: str) -> tuple[str | None, str | None]:
        """Resolve `go_id` via multi-hop alt_id / unambiguous replaced_by; reject cycles, obsolete, or root terms."""
        gid = go_id.strip()
        if not _GO_ID_RE.fullmatch(gid):
            return None, "invalid GO ID format"
        seen: set[str] = set()
        while True:
            if gid in seen:
                return None, f"cyclic GO replacement chain ({gid})"
            seen.add(gid)
            if gid in self._alt_ids:
                gid = self._alt_ids[gid]
                continue
            if gid in self._obsolete_replacements:
                reps = self._obsolete_replacements[gid]
                if len(reps) != 1:
                    return None, f"obsolete GO term without unique replacement ({gid})"
                gid = reps[0]
                continue
            break
        if gid not in self._names:
            return None, f"unknown GO term not in go-basic.obo ({gid})"
        if gid in GO_ROOT_TERMS:
            return None, f"uninformative root GO term ({gid})"
        return gid, None

    def term_name(self, go_id: str) -> str | None:
        canonical, _ = self.resolve_id(go_id)
        if canonical is not None:
            return self._names.get(canonical)
        return self._names.get(go_id.strip())

    def term_aspect(self, go_id: str) -> str | None:
        ns = self._namespaces.get(go_id.strip())
        return {
            "cellular_component": "C",
            "biological_process": "P",
            "molecular_function": "F",
        }.get(ns or "")

    def to_term_names(self) -> dict[str, str]:
        return dict(self._names)

    def content_sha256(self) -> tuple[str, int]:
        payload = json.dumps({
            "names": self._names,
            "namespaces": self._namespaces,
            "alt_ids": self._alt_ids,
            "obsolete_replacements": self._obsolete_replacements,
            "parents_isa": {k: list(v) for k, v in self._parents_isa.items()},
            "parents_part_of": {k: list(v) for k, v in self._parents_part_of.items()},
            "data_version": self.data_version,
        }, sort_keys=True).encode("utf-8")
        return hashlib.sha256(payload).hexdigest(), len(payload)

    def ancestors(
        self,
        go_id: str,
        *,
        include_self: bool = False,
        include_part_of: bool = True,
    ) -> frozenset[str]:
        """Compute cycle-safe transitive ancestors (is_a + optional part_of) for a GO term."""
        resolved, _ = self.resolve_id(go_id)
        start = resolved if resolved is not None else self._alt_ids.get(go_id.strip(), go_id.strip())
        if start not in self._names:
            return frozenset()
        key = (start, include_part_of)
        if key not in self._ancestor_cache:
            visited: set[str] = set()
            stack = list(self._parents_isa.get(start, ()))
            if include_part_of:
                stack.extend(self._parents_part_of.get(start, ()))
            while stack:
                cur = stack.pop()
                if cur in visited:
                    continue
                visited.add(cur)
                stack.extend(self._parents_isa.get(cur, ()))
                if include_part_of:
                    stack.extend(self._parents_part_of.get(cur, ()))
            self._ancestor_cache[key] = frozenset(visited)
        anc = self._ancestor_cache[key]
        return anc | {start} if include_self else anc

    def is_descendant_of(
        self,
        go_id: str,
        ancestor_id: str,
        *,
        include_self: bool = True,
        include_part_of: bool = True,
    ) -> bool:
        target = self._alt_ids.get(ancestor_id.strip(), ancestor_id.strip())
        return target in self.ancestors(go_id, include_self=include_self, include_part_of=include_part_of)


@dataclass(frozen=True)
class BtoMapping:
    bto_id: str
    canonical_bto_id: str
    bto_name: str | None
    target_id: str
    target_name: str | None
    target_type: str  # "tissue" or "cell_type"
    provenance: str


def _parse_xref_targets_from_obo(
    path: str | Path,
    *,
    source_prefix: str,
    target_type: str,
    max_bytes: int = MAX_BACKBONE_INPUT_BYTES,
    max_line_bytes: int = MAX_BACKBONE_LINE_BYTES,
) -> dict[str, set[tuple[str, str | None]]]:
    """Scan uberon-basic.obo or cl-basic.obo for `xref: BTO:...` -> `(UBERON|CL ID, name)`."""
    _, terms = _parse_obo_stanzas(path, max_bytes=max_bytes, max_line_bytes=max_line_bytes)
    bto_to_targets: dict[str, set[tuple[str, str | None]]] = collections.defaultdict(set)
    for st in terms:
        tid = normalise_curie(_strip_obo_comment(st.get("id", [""])[0])) or ""
        if not tid.startswith(f"{source_prefix}:"):
            continue
        if any(_strip_obo_comment(v).lower() == "true" for v in st.get("is_obsolete", [])):
            continue
        tname = st["name"][0].strip() if st.get("name") else None
        for xr in st.get("xref", []):
            xid = _extract_obo_xref_id(xr)
            if _BTO_ID_RE.fullmatch(xid):
                bto_to_targets[xid].add((tid, tname))
    return bto_to_targets


class BtoCrosswalk:
    """Deterministic BTO -> UBERON/CL crosswalk excluding BTO:0000000 and logging ambiguous/unmapped IDs."""

    def __init__(
        self,
        *,
        mappings: Mapping[str, BtoMapping],
        ambiguous: set[str] | frozenset[str] = frozenset(),
        bto_names: Mapping[str, str] | None = None,
        alt_ids: Mapping[str, str] | None = None,
        obsolete_replacements: Mapping[str, list[str]] | None = None,
        skipped_counts: Mapping[str, int] | None = None,
        skipped_examples: Mapping[str, list[str]] | None = None,
    ):
        self._mappings = dict(mappings)
        self._ambiguous = set(ambiguous)
        self._bto_names = dict(bto_names or {})
        self._alt_ids = dict(alt_ids or {})
        self._obsolete_replacements = {k: list(v) for k, v in (obsolete_replacements or {}).items()}
        self.skipped_counts = dict(skipped_counts or {})
        self.skipped_examples = {k: list(v) for k, v in (skipped_examples or {}).items()}

    def content_sha256(self) -> tuple[str, int]:
        payload = json.dumps({
            "mappings": {
                k: [m.canonical_bto_id, m.target_id, m.target_type, m.target_name, m.provenance]
                for k, m in sorted(self._mappings.items())
            },
            "ambiguous": sorted(self._ambiguous),
            "alt_ids": self._alt_ids,
            "obsolete_replacements": self._obsolete_replacements,
        }, sort_keys=True).encode("utf-8")
        return hashlib.sha256(payload).hexdigest(), len(payload)

    @classmethod
    def from_files(
        cls,
        *,
        bto_obo: str | Path | None = None,
        uberon_obo: str | Path | None = None,
        cl_obo: str | Path | None = None,
        crosswalk_tsv: str | Path | None = None,
        max_bytes: int = MAX_BACKBONE_INPUT_BYTES,
        max_line_bytes: int = MAX_BACKBONE_LINE_BYTES,
    ) -> "BtoCrosswalk":
        if not any([bto_obo, uberon_obo, cl_obo, crosswalk_tsv]):
            raise ValueError("provide at least one of bto_obo, uberon_obo, cl_obo, or crosswalk_tsv")

        bto_names: dict[str, str] = {}
        alt_ids: dict[str, str] = {}
        obsolete_replacements: dict[str, list[str]] = {}
        bto_direct_xrefs: dict[str, set[tuple[str, str | None, str]]] = collections.defaultdict(set)

        if bto_obo is not None:
            _, bto_terms = _parse_obo_stanzas(bto_obo, max_bytes=max_bytes, max_line_bytes=max_line_bytes)
            for st in bto_terms:
                bid = _strip_obo_comment(st.get("id", [""])[0])
                if not _BTO_ID_RE.fullmatch(bid):
                    continue
                is_obs = any(_strip_obo_comment(v).lower() == "true" for v in st.get("is_obsolete", []))
                if is_obs:
                    reps = [
                        _strip_obo_comment(v) for v in st.get("replaced_by", [])
                        if _BTO_ID_RE.fullmatch(_strip_obo_comment(v))
                    ]
                    obsolete_replacements[bid] = reps
                    continue
                if st.get("name"):
                    bto_names[bid] = st["name"][0].strip()
                for alt in st.get("alt_id", []):
                    alt_clean = _strip_obo_comment(alt)
                    if _BTO_ID_RE.fullmatch(alt_clean):
                        alt_ids[alt_clean] = bid
                for xr in st.get("xref", []):
                    xid = _extract_obo_xref_id(xr)
                    if _UBERON_CL_RE.fullmatch(xid):
                        ttype = "cell_type" if xid.startswith("CL:") else "tissue"
                        bto_direct_xrefs[bid].add((xid, None, ttype))

        candidates: dict[str, dict[str, tuple[str | None, str, str]]] = collections.defaultdict(dict)

        def _canonical_bto(raw_bid: str) -> str:
            b = raw_bid
            seen: set[str] = set()
            while b not in seen:
                seen.add(b)
                if b in alt_ids:
                    b = alt_ids[b]
                    continue
                if b in obsolete_replacements and len(obsolete_replacements[b]) == 1:
                    b = obsolete_replacements[b][0]
                    continue
                break
            return b

        if uberon_obo is not None:
            for raw_bid, targets in _parse_xref_targets_from_obo(
                uberon_obo, source_prefix="UBERON", target_type="tissue",
                max_bytes=max_bytes, max_line_bytes=max_line_bytes,
            ).items():
                cbid = _canonical_bto(raw_bid)
                for tid, tname in targets:
                    candidates[cbid][tid] = (tname, "tissue", "uberon_xref")

        if cl_obo is not None:
            for raw_bid, targets in _parse_xref_targets_from_obo(
                cl_obo, source_prefix="CL", target_type="cell_type",
                max_bytes=max_bytes, max_line_bytes=max_line_bytes,
            ).items():
                cbid = _canonical_bto(raw_bid)
                for tid, tname in targets:
                    candidates[cbid][tid] = (tname, "cell_type", "cl_xref")

        for raw_bid, targets in bto_direct_xrefs.items():
            cbid = _canonical_bto(raw_bid)
            for tid, tname, ttype in targets:
                candidates[cbid].setdefault(tid, (tname, ttype, "bto_xref"))

        overrides: dict[str, BtoMapping] = {}
        skipped_counts: collections.Counter[str] = collections.Counter()
        skipped_examples: dict[str, list[str]] = collections.defaultdict(list)
        if crosswalk_tsv is not None:
            lines = iter_bounded_lines(crosswalk_tsv, max_bytes=max_bytes, max_line_bytes=max_line_bytes)
            reader = csv.DictReader(lines, delimiter="\t", quoting=csv.QUOTE_NONE)
            if not reader.fieldnames or "bto_id" not in reader.fieldnames or "target_id" not in reader.fieldnames:
                raise ValueError(f"{crosswalk_tsv}: expected header with bto_id and target_id columns")
            for lineno, r in enumerate(reader, 2):
                raw_bid = (r.get("bto_id") or "").strip()
                bid = _canonical_bto(raw_bid)
                tid = normalise_curie((r.get("target_id") or "").strip()) or ""
                if not _BTO_ID_RE.fullmatch(bid) or bid == BTO_ROOT_TERM:
                    reason = "root BTO term in crosswalk TSV skipped" if bid == BTO_ROOT_TERM else "invalid bto_id in crosswalk TSV skipped"
                    skipped_counts[reason] += 1
                    if len(skipped_examples[reason]) < 10:
                        skipped_examples[reason].append(raw_bid or f"row:{lineno}")
                    continue
                if not _UBERON_CL_RE.fullmatch(tid):
                    raise ValueError(f"{crosswalk_tsv}: invalid target_id {tid!r} for {bid!r}")
                ttype = (r.get("target_type") or "").strip() or ("cell_type" if tid.startswith("CL:") else "tissue")
                tname = (r.get("target_name") or "").strip() or None
                bname = (r.get("bto_name") or "").strip() or bto_names.get(bid)
                if bname:
                    bto_names.setdefault(bid, bname)
                if bid in overrides and overrides[bid].target_id != tid:
                    raise ValueError(f"{crosswalk_tsv}: conflicting crosswalk rows for {bid!r}")
                overrides[bid] = BtoMapping(
                    bto_id=bid,
                    canonical_bto_id=bid,
                    bto_name=bname,
                    target_id=tid,
                    target_name=tname,
                    target_type=ttype,
                    provenance=(r.get("provenance") or "").strip() or "crosswalk_tsv",
                )

        mappings: dict[str, BtoMapping] = dict(overrides)
        ambiguous: set[str] = set()
        for cbid, target_map in candidates.items():
            if cbid == BTO_ROOT_TERM or cbid in overrides:
                continue
            if len(target_map) == 1:
                tid, (tname, ttype, prov) = next(iter(target_map.items()))
                mappings[cbid] = BtoMapping(
                    bto_id=cbid,
                    canonical_bto_id=cbid,
                    bto_name=bto_names.get(cbid),
                    target_id=tid,
                    target_name=tname,
                    target_type=ttype,
                    provenance=prov,
                )
            elif len(target_map) > 1:
                ambiguous.add(cbid)

        mappings.pop(BTO_ROOT_TERM, None)
        return cls(
            mappings=mappings,
            ambiguous=ambiguous,
            bto_names=bto_names,
            alt_ids=alt_ids,
            obsolete_replacements=obsolete_replacements,
            skipped_counts=skipped_counts,
            skipped_examples=skipped_examples,
        )

    @classmethod
    def from_tsv(
        cls,
        path: str | Path,
        *,
        max_bytes: int = MAX_BACKBONE_INPUT_BYTES,
        max_line_bytes: int = MAX_BACKBONE_LINE_BYTES,
    ) -> "BtoCrosswalk":
        return cls.from_files(crosswalk_tsv=path, max_bytes=max_bytes, max_line_bytes=max_line_bytes)

    def to_tsv(self, path: str | Path) -> Path:
        out = assert_no_symlink_components(path)
        if out.exists():
            raise FileExistsError(f"{out} already exists; refusing to overwrite")
        out.parent.mkdir(parents=True, exist_ok=True)
        buf = io.StringIO()
        w = csv.writer(buf, delimiter="\t", lineterminator="\n")
        w.writerow(["bto_id", "bto_name", "target_id", "target_name", "target_type", "provenance"])
        for bid in sorted(self._mappings):
            m = self._mappings[bid]
            w.writerow([m.canonical_bto_id, m.bto_name or "", m.target_id, m.target_name or "", m.target_type, m.provenance])
        write_bytes_new(out, buf.getvalue().encode("utf-8"))
        return out

    def _canonical_id(self, bto_id: str) -> tuple[str | None, str | None]:
        bid = bto_id.strip()
        if not _BTO_ID_RE.fullmatch(bid):
            return None, "invalid BTO ID format"
        seen: set[str] = set()
        while True:
            if bid in seen:
                return None, f"cyclic BTO replacement chain ({bid})"
            seen.add(bid)
            if bid in self._alt_ids:
                bid = self._alt_ids[bid]
                continue
            if bid in self._obsolete_replacements:
                reps = self._obsolete_replacements[bid]
                if len(reps) != 1:
                    return None, f"obsolete BTO term without unique replacement ({bid})"
                bid = reps[0]
                continue
            break
        if bid == BTO_ROOT_TERM:
            return None, f"uninformative root ontology term {BTO_ROOT_TERM}"
        return bid, None

    def resolve(self, bto_id: str) -> BtoMapping | None:
        cbid, reason = self._canonical_id(bto_id)
        if reason is not None or cbid is None:
            return None
        if cbid in self._ambiguous:
            return None
        m = self._mappings.get(cbid)
        if m is None:
            return None
        if cbid != bto_id.strip():
            return BtoMapping(
                bto_id=bto_id.strip(),
                canonical_bto_id=cbid,
                bto_name=m.bto_name,
                target_id=m.target_id,
                target_name=m.target_name,
                target_type=m.target_type,
                provenance=m.provenance,
            )
        return m

    def explain_unmapped(self, bto_id: str) -> str:
        cbid, reason = self._canonical_id(bto_id)
        if reason is not None:
            return reason
        if cbid in self._ambiguous:
            return "ambiguous BTO->UBERON/CL crosswalk (maps to multiple terms)"
        if cbid not in self._mappings:
            return "unmapped BTO term (no UBERON/CL crosswalk)"
        return "mapped"

    def bto_name(self, bto_id: str) -> str | None:
        cbid, _ = self._canonical_id(bto_id)
        if cbid and cbid in self._bto_names:
            return self._bto_names[cbid]
        return self._bto_names.get(bto_id.strip())


def _norm_ensp(raw: str) -> str | None:
    s = raw.strip()
    if s.startswith("9606."):
        s = s[5:]
    m = _ENSP_RE.fullmatch(s)
    return m.group(1) if m else None


def _norm_ensg(raw: str) -> str | None:
    m = _ENSG_RE.fullmatch(raw.strip())
    return m.group(1) if m else None


class EnspGeneResolver:
    """Resolves human Ensembl protein IDs (`ENSP...`) to Ensembl gene IDs (`ENSG...`) without silent drops."""

    def __init__(
        self,
        mapping: Mapping[str, tuple[str, str | None] | str],
        *,
        ambiguous: set[str] | frozenset[str] = frozenset(),
        skipped_counts: Mapping[str, int] | None = None,
        skipped_examples: Mapping[str, list[str]] | None = None,
    ):
        self._map: dict[str, tuple[str, str | None]] = {}
        for ensp, val in mapping.items():
            key = _norm_ensp(ensp) or ensp.strip()
            if isinstance(val, tuple):
                self._map[key] = (_norm_ensg(val[0]) or val[0], val[1])
            else:
                self._map[key] = (_norm_ensg(val) or val, None)
        self._ambiguous = {_norm_ensp(a) or a.strip() for a in ambiguous}
        self.skipped_counts = dict(skipped_counts or {})
        self.skipped_examples = {k: list(v) for k, v in (skipped_examples or {}).items()}

    def content_sha256(self) -> tuple[str, int]:
        payload = json.dumps({
            "map": {k: list(v) for k, v in sorted(self._map.items())},
            "ambiguous": sorted(self._ambiguous),
        }, sort_keys=True).encode("utf-8")
        return hashlib.sha256(payload).hexdigest(), len(payload)

    @classmethod
    def from_pairs(cls, pairs: Iterator[tuple[str, str, str | None]]) -> "EnspGeneResolver":
        by_ensp: dict[str, set[tuple[str, str | None]]] = collections.defaultdict(set)
        skipped_counts: collections.Counter[str] = collections.Counter()
        skipped_examples: dict[str, list[str]] = collections.defaultdict(list)
        for raw_ensp, raw_ensg, raw_sym in pairs:
            ensp = _norm_ensp(raw_ensp)
            ensg = _norm_ensg(raw_ensg)
            if ensp is None or ensg is None:
                reason = "malformed ENSP or ENSG row in ENSP map skipped"
                skipped_counts[reason] += 1
                if len(skipped_examples[reason]) < 10:
                    skipped_examples[reason].append(f"{raw_ensp!r}->{raw_ensg!r}")
                continue
            sym = raw_sym.strip() if isinstance(raw_sym, str) and raw_sym.strip() else None
            by_ensp[ensp].add((ensg, sym))

        resolved: dict[str, tuple[str, str | None]] = {}
        ambiguous: set[str] = set()
        for ensp, targets in by_ensp.items():
            gene_ids = {t[0] for t in targets}
            if len(gene_ids) == 1:
                ensg = next(iter(gene_ids))
                syms = sorted({t[1] for t in targets if t[1]})
                resolved[ensp] = (ensg, syms[0] if syms else None)
            else:
                ambiguous.add(ensp)
        return cls(resolved, ambiguous=ambiguous, skipped_counts=skipped_counts, skipped_examples=skipped_examples)

    @classmethod
    def from_tsv(
        cls,
        path: str | Path,
        *,
        max_bytes: int = MAX_BACKBONE_INPUT_BYTES,
        max_line_bytes: int = MAX_BACKBONE_LINE_BYTES,
    ) -> "EnspGeneResolver":
        lines = iter_bounded_lines(path, max_bytes=max_bytes, max_line_bytes=max_line_bytes)
        short_rows = 0
        short_examples: list[str] = []

        def _iter_pairs() -> Iterator[tuple[str, str, str | None]]:
            nonlocal short_rows
            ensp_idx, ensg_idx, sym_idx = 0, 1, 2
            first: str | None = None
            for raw in lines:
                if not raw.strip() or raw.lstrip().startswith("#"):
                    continue
                first = raw
                break
            if first is None:
                return
            cols0 = [c.strip() for c in first.split("\t")]
            lower0 = [c.lower() for c in cols0]
            has_header = any(
                k in lower0
                for k in (
                    "ensp",
                    "ensp_id",
                    "protein_id",
                    "ensembl_protein_id",
                    "protein stable id",
                    "gene stable id",
                    "ensg",
                    "ensg_id",
                    "ensembl_gene_id",
                    "gene_id",
                )
            )
            if has_header:
                for i, h in enumerate(lower0):
                    if h in ("ensp", "ensp_id", "protein_id", "ensembl_protein_id", "protein stable id"):
                        ensp_idx = i
                    elif h in ("ensg", "ensg_id", "gene_id", "ensembl_gene_id", "gene stable id"):
                        ensg_idx = i
                    elif h in ("symbol", "gene_name", "gene_symbol", "hgnc_symbol", "gene name"):
                        sym_idx = i
            else:
                if len(cols0) >= 2:
                    yield cols0[0], cols0[1], (cols0[2] if len(cols0) > 2 else None)
                else:
                    short_rows += 1
                    if len(short_examples) < 10:
                        short_examples.append(first[:80])

            for line in lines:
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                cols = line.split("\t")
                if len(cols) <= max(ensp_idx, ensg_idx):
                    short_rows += 1
                    if len(short_examples) < 10:
                        short_examples.append(line[:80])
                    continue
                sym = cols[sym_idx] if len(cols) > sym_idx else None
                yield cols[ensp_idx], cols[ensg_idx], sym

        res = cls.from_pairs(_iter_pairs())
        if short_rows:
            reason = "short malformed row in ENSP TSV skipped"
            res.skipped_counts[reason] = res.skipped_counts.get(reason, 0) + short_rows
            res.skipped_examples[reason] = short_examples
        return res

    @classmethod
    def from_gtf(
        cls,
        path: str | Path,
        *,
        max_bytes: int = MAX_BACKBONE_INPUT_BYTES,
        max_line_bytes: int = MAX_BACKBONE_LINE_BYTES,
    ) -> "EnspGeneResolver":
        lines = iter_bounded_lines(path, max_bytes=max_bytes, max_line_bytes=max_line_bytes)

        def _iter_pairs() -> Iterator[tuple[str, str, str | None]]:
            for line in lines:
                if not line or line.startswith("#"):
                    continue
                cols = line.split("\t")
                if len(cols) < 9 or "protein_id" not in cols[8]:
                    continue
                attrs = dict(_GTF_ATTR_RE.findall(cols[8]))
                pid = attrs.get("protein_id")
                gid = attrs.get("gene_id")
                if pid and gid:
                    yield pid, gid, attrs.get("gene_name")

        return cls.from_pairs(_iter_pairs())

    @classmethod
    def from_sqlite(cls, db_path: str | Path) -> "EnspGeneResolver":
        path = assert_no_symlink_components(db_path)
        if not path.is_file():
            raise FileNotFoundError(f"sqlite database is missing: {path}")
        resolved_db = path.resolve(strict=True)
        conn = sqlite3.connect(resolved_db.as_uri() + "?mode=ro", uri=True)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            pairs: list[tuple[str, str, str | None]] = []
            if "ensp_to_ensg" in tables:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(ensp_to_ensg)")}
                sym_col = "gene_symbol" if "gene_symbol" in cols else ("symbol" if "symbol" in cols else "NULL")
                for ensp, ensg, sym in conn.execute(f"SELECT ensp_id, ensg_id, {sym_col} FROM ensp_to_ensg"):
                    pairs.append((str(ensp), str(ensg), sym))
            elif {"keys", "terms"} <= tables:
                sql = (
                    "SELECT k.key, t.id, json_extract(t.record, '$.name') "
                    "FROM keys k JOIN terms t ON t.seq = k.seq "
                    "WHERE lower(k.key) LIKE 'ensp:%' AND t.taxon = 'NCBITaxon:9606'"
                )
                for key, ensg_id, name in conn.execute(sql):
                    ensp = key.split(":", 1)[1]
                    pairs.append((ensp, ensg_id, name))
            else:
                raise ValueError(f"{path}: expected 'ensp_to_ensg' or registry ('keys','terms') tables")
        finally:
            conn.close()
        return cls.from_pairs(iter(pairs))

    def resolve_ensp(self, ensp_id: str) -> tuple[str, str | None] | None:
        key = _norm_ensp(ensp_id) or ensp_id.strip()
        if key in self._ambiguous:
            return None
        return self._map.get(key)

    def is_ambiguous(self, ensp_id: str) -> bool:
        key = _norm_ensp(ensp_id) or ensp_id.strip()
        return key in self._ambiguous


_DEFAULT_GTEX_TISSUES: dict[str, tuple[str, str, str]] = {
    "Adipose_Subcutaneous": ("UBERON:0002190", "subcutaneous adipose tissue", "tissue"),
    "Adipose_Visceral_Omentum": ("UBERON:0010414", "visceral adipose tissue", "tissue"),
    "Adrenal_Gland": ("UBERON:0002369", "adrenal gland", "tissue"),
    "Artery_Aorta": ("UBERON:0001496", "aorta", "tissue"),
    "Artery_Coronary": ("UBERON:0001621", "coronary artery", "tissue"),
    "Artery_Tibial": ("UBERON:0007610", "tibial artery", "tissue"),
    "Bladder": ("UBERON:0001255", "urinary bladder", "tissue"),
    "Brain_Amygdala": ("UBERON:0001876", "amygdala", "tissue"),
    "Brain_Anterior_cingulate_cortex_BA24": ("UBERON:0009835", "anterior cingulate cortex", "tissue"),
    "Brain_Caudate_basal_ganglia": ("UBERON:0001873", "caudate nucleus", "tissue"),
    "Brain_Cerebellar_Hemisphere": ("UBERON:0002245", "cerebellar hemisphere", "tissue"),
    "Brain_Cerebellum": ("UBERON:0002037", "cerebellum", "tissue"),
    "Brain_Cortex": ("UBERON:0000956", "cerebral cortex", "tissue"),
    "Brain_Frontal_Cortex_BA9": ("UBERON:0009834", "dorsolateral prefrontal cortex", "tissue"),
    "Brain_Hippocampus": ("UBERON:0001954", "Ammon's horn", "tissue"),
    "Brain_Hypothalamus": ("UBERON:0001898", "hypothalamus", "tissue"),
    "Brain_Nucleus_accumbens_basal_ganglia": ("UBERON:0001882", "nucleus accumbens", "tissue"),
    "Brain_Putamen_basal_ganglia": ("UBERON:0001874", "putamen", "tissue"),
    "Brain_Spinal_cord_cervical_c-1": ("UBERON:0002726", "cervical spinal cord", "tissue"),
    "Brain_Substantia_nigra": ("UBERON:0002038", "substantia nigra", "tissue"),
    "Breast_Mammary_Tissue": ("UBERON:0008367", "breast epithelium", "tissue"),
    "Cells_Cultured_fibroblasts": ("CL:0000057", "fibroblast", "cell_type"),
    "Cells_EBV-transformed_lymphocytes": ("CL:0000542", "lymphocyte", "cell_type"),
    "Cells_Transformed_fibroblasts": ("CL:0000057", "fibroblast", "cell_type"),
    "Cervix_Ectocervix": ("UBERON:0012249", "ectocervix", "tissue"),
    "Cervix_Endocervix": ("UBERON:0000458", "endocervix", "tissue"),
    "Colon_Sigmoid": ("UBERON:0001159", "sigmoid colon", "tissue"),
    "Colon_Transverse": ("UBERON:0001157", "transverse colon", "tissue"),
    "Esophagus_Gastroesophageal_Junction": ("UBERON:0007650", "esophagogastric junction", "tissue"),
    "Esophagus_Mucosa": ("UBERON:0002469", "esophagus mucosa", "tissue"),
    "Esophagus_Muscularis": ("UBERON:0004648", "esophagus muscularis mucosa", "tissue"),
    "Fallopian_Tube": ("UBERON:0003889", "fallopian tube", "tissue"),
    "Heart_Atrial_Appendage": ("UBERON:0006631", "right auricle", "tissue"),
    "Heart_Left_Ventricle": ("UBERON:0002084", "heart left ventricle", "tissue"),
    "Kidney_Cortex": ("UBERON:0001225", "cortex of kidney", "tissue"),
    "Kidney_Medulla": ("UBERON:0000362", "renal medulla", "tissue"),
    "Liver": ("UBERON:0002107", "liver", "tissue"),
    "Lung": ("UBERON:0002048", "lung", "tissue"),
    "Minor_Salivary_Gland": ("UBERON:0001830", "minor salivary gland", "tissue"),
    "Muscle_Skeletal": ("UBERON:0001134", "skeletal muscle tissue", "tissue"),
    "Nerve_Tibial": ("UBERON:0001323", "tibial nerve", "tissue"),
    "Ovary": ("UBERON:0000992", "ovary", "tissue"),
    "Pancreas": ("UBERON:0001264", "pancreas", "tissue"),
    "Pituitary": ("UBERON:0000007", "pituitary gland", "tissue"),
    "Prostate": ("UBERON:0002367", "prostate gland", "tissue"),
    "Skin_Not_Sun_Exposed_Suprapubic": ("UBERON:0036149", "suprapubic skin", "tissue"),
    "Skin_Sun_Exposed_Lower_leg": ("UBERON:0004264", "skin of lower leg", "tissue"),
    "Small_Intestine_Terminal_Ileum": ("UBERON:0002116", "ileum", "tissue"),
    "Spleen": ("UBERON:0002106", "spleen", "tissue"),
    "Stomach": ("UBERON:0000945", "stomach", "tissue"),
    "Testis": ("UBERON:0000473", "testis", "tissue"),
    "Thyroid": ("UBERON:0002046", "thyroid gland", "tissue"),
    "Uterus": ("UBERON:0000995", "uterus", "tissue"),
    "Vagina": ("UBERON:0000996", "vagina", "tissue"),
    "Whole_Blood": ("UBERON:0000178", "blood", "tissue"),
}


def _norm_gtex_tissue_key(raw: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", raw.strip().lower()).strip("_")


class GtexTissueMapper:
    """Deterministic GTEx SMTSD tissue name -> UBERON/CL mapper."""

    def __init__(
        self,
        extra: Mapping[str, tuple[str, str, str]] | None = None,
        *,
        skipped_counts: Mapping[str, int] | None = None,
        skipped_examples: Mapping[str, list[str]] | None = None,
    ):
        self._by_norm: dict[str, tuple[str, str, str, str]] = {}
        for canonical, (uid, uname, btype) in _DEFAULT_GTEX_TISSUES.items():
            self._by_norm[_norm_gtex_tissue_key(canonical)] = (canonical, uid, uname, btype)
        for canonical, (uid, uname, btype) in (extra or {}).items():
            norm_id = normalise_curie(uid) or uid
            if not _UBERON_CL_RE.fullmatch(norm_id):
                raise ValueError(f"GTEx tissue crosswalk target must be UBERON/CL, got {uid!r}")
            self._by_norm[_norm_gtex_tissue_key(canonical)] = (canonical, norm_id, uname, btype)
        self.skipped_counts = dict(skipped_counts or {})
        self.skipped_examples = {k: list(v) for k, v in (skipped_examples or {}).items()}

    def content_sha256(self) -> tuple[str, int]:
        payload = json.dumps(
            {k: list(v) for k, v in sorted(self._by_norm.items())},
            sort_keys=True,
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest(), len(payload)

    @classmethod
    def from_tsv(
        cls,
        path: str | Path,
        *,
        max_bytes: int = MAX_BACKBONE_INPUT_BYTES,
        max_line_bytes: int = MAX_BACKBONE_LINE_BYTES,
    ) -> "GtexTissueMapper":
        lines = iter_bounded_lines(path, max_bytes=max_bytes, max_line_bytes=max_line_bytes)
        reader = csv.DictReader(lines, delimiter="\t", quoting=csv.QUOTE_NONE)
        if not reader.fieldnames or "tissue" not in reader.fieldnames or "biosample_id" not in reader.fieldnames:
            raise ValueError(f"{path}: expected header with tissue and biosample_id columns")
        extra: dict[str, tuple[str, str, str]] = {}
        skipped_counts: collections.Counter[str] = collections.Counter()
        skipped_examples: dict[str, list[str]] = collections.defaultdict(list)
        for lineno, r in enumerate(reader, 2):
            tname = (r.get("tissue") or "").strip()
            bid = normalise_curie((r.get("biosample_id") or "").strip()) or ""
            bname = (r.get("biosample_name") or "").strip() or tname
            btype = (r.get("biosample_type") or "").strip() or ("cell_type" if bid.startswith("CL:") else "tissue")
            if tname and bid:
                extra[tname] = (bid, bname, btype)
            else:
                reason = "malformed row missing tissue or biosample_id in GTEx tissue crosswalk skipped"
                skipped_counts[reason] += 1
                if len(skipped_examples[reason]) < 10:
                    skipped_examples[reason].append(f"{tname or '?'}->{bid or '?'} (row:{lineno})")
        return cls(extra, skipped_counts=skipped_counts, skipped_examples=skipped_examples)

    def resolve(self, raw_tissue: str) -> tuple[str, str, str, str] | None:
        """Return `(canonical_tissue_code, biosample_id, biosample_name, biosample_type)` or None."""
        return self._by_norm.get(_norm_gtex_tissue_key(raw_tissue))
