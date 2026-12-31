"""Offline dataset accession normalization and mirror crosswalk loading."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import functools
from pathlib import Path
import re

from a4b.registry import find_repo_root

MAX_ALIAS_DEPTH = 8
ALIAS_TSV_HEADER = ("alias_id", "canonical_id", "source", "relation")

_REPO_PREFIX_RE = re.compile(
    r"^(?:GEO|SRA|ENA|BioProject|ArrayExpress)\s*:\s*",
    flags=re.IGNORECASE,
)
_E_GEOD_RE = re.compile(r"^E-GEOD-(\d+)$", flags=re.IGNORECASE)
_E_ACC_RE = re.compile(r"^E-([A-Z]{3,8})-(\d+)$", flags=re.IGNORECASE)
_S_ACC_RE = re.compile(r"^S-([A-Z]{2,10}\d+)$", flags=re.IGNORECASE)
_UPPER_ACC_RE = re.compile(
    r"^(?:"
    r"GS[EM]\d+|GDS\d+|GPL\d+|"
    r"PRJ[NED][A-Z]\d+|"
    r"[ESD]R[APRSX]\d+|"
    r"SAM[NED][A-Z]?\d+|"
    r"PXD\d+|MSV\d+|MTBLS\d+|EGA[DSC]\d+|"
    r"TCGA-[A-Z0-9-]+|CRA\d+|CNP\d+|OMIX\d+"
    r")$",
    flags=re.IGNORECASE,
)
_DBGAP_RE = re.compile(r"^phs(\d+(?:\.v\d+\.p\d+)?)$", flags=re.IGNORECASE)


def normalize_dataset_accession(raw: str) -> str:
    """Strip repository prefixes, canonicalize accession case, and map E-GEOD-N to GSEN."""
    if not isinstance(raw, str):
        raise TypeError(f"dataset accession must be str, got {type(raw).__name__}")
    val = raw.strip()
    if not val:
        return ""
    val = _REPO_PREFIX_RE.sub("", val, count=1).strip()
    if not val:
        return ""
    m = _E_GEOD_RE.match(val)
    if m:
        return f"GSE{m.group(1)}"
    m = _E_ACC_RE.match(val)
    if m:
        return f"E-{m.group(1).upper()}-{m.group(2)}"
    m = _S_ACC_RE.match(val)
    if m:
        return f"S-{m.group(1).upper()}"
    if _UPPER_ACC_RE.match(val):
        return val.upper()
    m = _DBGAP_RE.match(val)
    if m:
        return f"phs{m.group(1).lower()}"
    return val


@functools.lru_cache(maxsize=16)
def _load_dataset_aliases_cached(alias_path_str: str, mtime_ns: int, size: int) -> dict[str, str]:
    path = Path(alias_path_str)
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines:
        raise ValueError(f"{path} is empty; expected header {list(ALIAS_TSV_HEADER)}")
    header = tuple(lines[0].split("\t"))
    if header != ALIAS_TSV_HEADER:
        raise ValueError(f"{path} has header {list(header)}; expected {list(ALIAS_TSV_HEADER)}")

    aliases: dict[str, str] = {}
    seen_cf: dict[str, str] = {}
    for lineno, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != 4:
            raise ValueError(f"{path}:{lineno}: expected 4 tab-separated columns, got {len(parts)}")
        alias_raw, canonical_raw, source, relation = (p.strip() for p in parts)
        if not alias_raw or not canonical_raw or not source or not relation:
            raise ValueError(f"{path}:{lineno}: empty required field in alias row")
        alias_id = normalize_dataset_accession(alias_raw)
        canonical_id = normalize_dataset_accession(canonical_raw)
        alias_cf = alias_id.casefold()
        canonical_cf = canonical_id.casefold()
        if alias_cf == canonical_cf:
            raise ValueError(f"{path}:{lineno}: self-mapping {alias_raw!r} -> {canonical_raw!r}")
        if alias_cf in seen_cf:
            raise ValueError(
                f"{path}:{lineno}: duplicate alias_id {alias_id!r} "
                f"(existing target {seen_cf[alias_cf]!r}, new target {canonical_id!r})"
            )
        seen_cf[alias_cf] = canonical_id
        aliases[alias_id] = canonical_id
    return aliases


def load_dataset_aliases(repo_root: Path | None = None) -> dict[str, str]:
    """Load `registry/dataset_aliases.tsv`, cached by resolved path and stat metadata."""
    root = Path(repo_root).resolve() if repo_root is not None else find_repo_root()
    alias_path = root / "registry" / "dataset_aliases.tsv"
    if alias_path.is_symlink():
        raise ValueError(f"{alias_path} must not be a symlink")
    if not alias_path.is_file():
        return {}
    st = alias_path.stat()
    return dict(_load_dataset_aliases_cached(str(alias_path.resolve()), st.st_mtime_ns, st.st_size))


def canonical_dataset_key(raw: str, alias_map: Mapping[str, str] | None = None) -> str:
    """Return casefolded canonical dataset key after normalization and bounded alias traversal."""
    aliases = load_dataset_aliases() if alias_map is None else alias_map
    cur = normalize_dataset_accession(raw)
    if not cur:
        return ""
    cur_cf = cur.casefold()
    trail: list[str] = [cur_cf]
    index_by_cf: dict[str, int] = {cur_cf: 0}

    for _ in range(MAX_ALIAS_DEPTH):
        nxt = aliases.get(cur)
        if nxt is None:
            nxt = aliases.get(cur_cf)
        if nxt is None:
            break
        nxt_norm = normalize_dataset_accession(nxt)
        if not nxt_norm:
            break
        nxt_cf = nxt_norm.casefold()
        if nxt_cf in index_by_cf:
            # Collapse all cycle members to a single deterministic representative.
            return min(trail[index_by_cf[nxt_cf]:])
        index_by_cf[nxt_cf] = len(trail)
        trail.append(nxt_cf)
        cur = nxt_norm
        cur_cf = nxt_cf
    return cur_cf


def canonicalize_dataset_ids(ids: Iterable[str], alias_map: Mapping[str, str] | None = None) -> set[str]:
    """Return canonical casefolded keys for an iterable of raw dataset accessions."""
    aliases = load_dataset_aliases() if alias_map is None else alias_map
    return {key for raw in ids if (key := canonical_dataset_key(raw, aliases))}
