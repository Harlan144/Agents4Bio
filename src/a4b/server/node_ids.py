"""Canonical node-ID validation helpers shared by `a4b.server.fts` and `web/build.py`."""

from __future__ import annotations

import re

_PARTICIPANT_KINDS = (
    "gene|rna|protein|chemical|disease|anatomy|cell_type|phenotype|organism|"
    "complex|variant|cell_line|exposure|pathway_or_process|cellular_component|"
    "gene_set|measured_outcome|concept|other"
)

_STRICT_ONTOLOGY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^MONDO:[0-9]{7}$"),
    re.compile(r"^UBERON:[0-9]{7}$"),
    re.compile(r"^PO:[0-9]{7}$"),
    re.compile(r"^WBbt:[0-9]{7}$"),
    re.compile(r"^CL:[0-9]{7}$"),
    re.compile(r"^MP:[0-9]{7}$"),
    re.compile(r"^CHEBI:[0-9]+$"),
    re.compile(r"^MeSH:D[0-9]+$"),
    re.compile(r"^NCBITaxon:[0-9]+$"),
    re.compile(r"^OBI:[0-9]+$"),
    re.compile(r"^EFO:[0-9]+$"),
    re.compile(r"^CHMO:[0-9]{7}$"),
    re.compile(r"^STATO:[0-9]{7}$"),
    re.compile(r"^NCIT:C[0-9]+$"),
    re.compile(r"^OBA:(?:[0-9]{7}|VT[0-9]{7})$"),
    re.compile(r"^GO:[0-9]{7}$"),
    re.compile(r"^HP:[0-9]{7}$"),
    re.compile(r"^DOID:[0-9]+$"),
    re.compile(r"^WBPhenotype:[0-9]+$"),
    re.compile(r"^UniProt:[A-Za-z0-9_-]{4,16}$"),
    re.compile(r"^CONCEPT:[A-Z0-9][A-Z0-9_.-]{1,39}$"),
    re.compile(r"^(?:DEF|SIG):[A-Za-z0-9_.-]{1,40}$"),
    re.compile(r"^(?:HGNC|MGI|RGD|ZFIN|SGD|WB|FB):[A-Za-z0-9_.-]{1,40}$"),
    re.compile(r"^FPLX:[A-Za-z0-9_.-]{1,80}$"),
)

_RESERVED_COLON_PREFIX_RE = re.compile(
    r"^(?:MONDO|UBERON|PO|WBbt|CL|MP|CHEBI|MeSH|NCBITaxon|OBI|EFO|CHMO|STATO|NCIT|OBA|GO|HP|DOID|WBPhenotype|UniProt|CONCEPT|DEF|SIG|"
    r"HGNC|MGI|RGD|ZFIN|SGD|WB|FB|FPLX|UNRESOLVED|PENDING):"
)

# Bare registry IDs allow balanced parentheses for real gene symbols like yeast tRNA `tA(AGC)D`.
_BARE_REGISTRY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*(?:\([A-Za-z0-9_.-]+\)[A-Za-z0-9_.-]*)*$")
_NODE_ID_RE = re.compile(rf"^(?:(?:PMC[0-9A-Z_]+|PMID[0-9]+|DOI_[A-Za-z0-9_]+):)?({_PARTICIPANT_KINDS}):(.+)$")
_PERTURB_NODE_ID_RE = re.compile(
    rf"^(?:(?:PMC[0-9A-Z_]+|PMID[0-9]+|DOI_[A-Za-z0-9_]+):)?perturbation:"
    rf"(?:knockout|knockdown|overexpression|mutation|treatment|other) ({_PARTICIPANT_KINDS}):(.+)$"
)
_GENE_SET_INNER_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}:[A-Za-z0-9_.-]{1,80}$")
_PAPER_SCOPED_NODE_ID_RE = re.compile(
    rf"^(?:PMC[0-9A-Z_]+|PMID[0-9]+|DOI_[A-Za-z0-9_]+):"
    rf"(?:({_PARTICIPANT_KINDS}):(.+)|"
    rf"perturbation:(?:knockout|knockdown|overexpression|mutation|treatment|other) ({_PARTICIPANT_KINDS}):(.+))$"
)


def has_unsafe_text_chars(val: str) -> bool:
    """Return True if `val` contains ASCII control characters, DEL, or UTF-16 surrogates."""
    for ch in val:
        cp = ord(ch)
        if cp < 0x20 or cp == 0x7F or (0xD800 <= cp <= 0xDFFF):
            return True
    return False


def _is_valid_single_registry_or_key(val: str, *, allow_gene_set_source: bool = False) -> bool:
    if not val or len(val) > 100 or not val.isascii() or has_unsafe_text_chars(val):
        return False
    if any(p.fullmatch(val) for p in _STRICT_ONTOLOGY_PATTERNS):
        return True
    if _RESERVED_COLON_PREFIX_RE.match(val):
        return False
    if ":" in val:
        return allow_gene_set_source and bool(_GENE_SET_INNER_RE.fullmatch(val))
    return len(val) <= 64 and bool(_BARE_REGISTRY_ID_RE.fullmatch(val))


def _is_valid_registry_or_key(
    val: str,
    *,
    allow_gene_set_source: bool = False,
    allow_compound_of: bool = False,
) -> bool:
    if _is_valid_single_registry_or_key(val, allow_gene_set_source=allow_gene_set_source):
        return True
    if allow_compound_of and " of " in val:
        parts = val.split(" of ")
        if len(parts) != 2:
            return False
        return (
            _is_valid_single_registry_or_key(parts[0], allow_gene_set_source=False)
            and _is_valid_single_registry_or_key(parts[1], allow_gene_set_source=False)
        )
    return False


def is_full_node_id(raw_node: str | None) -> bool:
    """Return True if `raw_node` is a full `<kind>:<key>` or `perturbation:...` node ID (not a bare registry ID)."""
    if not is_valid_node_id(raw_node):
        return False
    node = str(raw_node).strip()
    return bool(_PERTURB_NODE_ID_RE.fullmatch(node) or _NODE_ID_RE.fullmatch(node))


def is_valid_node_id(raw_node: str | None) -> bool:
    """Return True if `raw_node` matches strict canonical registry ID or map node ID syntax."""
    if raw_node is None or not isinstance(raw_node, str):
        return False
    node = raw_node.strip()
    if not node or len(node) > 256 or not node.isascii() or has_unsafe_text_chars(node):
        return False
    if ".." in node or "/" in node or "\\" in node or ";" in node or "'" in node or '"' in node:
        return False
    if _is_valid_registry_or_key(node, allow_gene_set_source=False, allow_compound_of=True):
        return True
    m_pert = _PERTURB_NODE_ID_RE.fullmatch(node)
    if m_pert and _is_valid_registry_or_key(
        m_pert.group(2),
        allow_gene_set_source=(m_pert.group(1) == "gene_set"),
        allow_compound_of=False,
    ):
        return True
    m_node = _NODE_ID_RE.fullmatch(node)
    if m_node and _is_valid_registry_or_key(
        m_node.group(2),
        allow_gene_set_source=(m_node.group(1) == "gene_set"),
        allow_compound_of=(m_node.group(1) == "measured_outcome"),
    ):
        return True
    return False


def is_paper_scoped_node_id(raw_node: str | None) -> bool:
    """Return True if `raw_node` is a paper-scoped node ID with a safe non-empty trimmed suffix."""
    if raw_node is None or not isinstance(raw_node, str):
        return False
    if not raw_node or len(raw_node) > 256 or raw_node != raw_node.strip() or has_unsafe_text_chars(raw_node):
        return False
    if ".." in raw_node or "/" in raw_node or "\\" in raw_node:
        return False
    match = _PAPER_SCOPED_NODE_ID_RE.fullmatch(raw_node)
    if match is None:
        return False
    suffix = match.group(2) if match.group(2) is not None else match.group(4)
    return bool(suffix) and suffix == suffix.strip()


def is_valid_node_lookup_id(raw_node: str | None) -> bool:
    """Return True if `raw_node` is a trimmed canonical node/registry ID or paper-scoped free-text node ID."""
    if raw_node is None or not isinstance(raw_node, str) or raw_node != raw_node.strip():
        return False
    return is_valid_node_id(raw_node) or is_paper_scoped_node_id(raw_node)
