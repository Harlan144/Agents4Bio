"""The content hash of a claims.yaml: sha256 of the canonical form of its parsed value.

Comments, whitespace, quoting, mapping key order and the order of the top-level claims do not change it; types, values and
the order of every other list do.
It decides when a review of the claims is out of date. The merge gate (scripts/ci_paper_gate.py) keeps its own copy, and a test holds the
two equal. This module imports only PyYAML so that the desk feed can use it."""

from __future__ import annotations

import collections
import datetime
import hashlib
import json
import re
from typing import Any

import yaml

from a4b.yaml_bounds import BoundedSafeLoader, bounded_load  # noqa: F401


_CONTENT_SHA_CACHE_MAXSIZE = 16384
_CONTENT_SHA_CACHE: collections.OrderedDict[tuple[bytes, bool], str] = collections.OrderedDict()

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class ClaimsHashError(ValueError):
    """The claims.yaml bytes do not parse to a value that can be hashed."""


def _canonical(obj: Any) -> str:
    """A deterministic text for a parsed YAML value: types are kept apart (1, 1.0, "1" and true all differ), mapping keys
    are sorted, and list order counts."""
    if obj is None:
        return "n"
    if isinstance(obj, bool):
        return f"b{int(obj)}"
    if isinstance(obj, int):
        return f"i{obj:x}"
    if isinstance(obj, float):
        return f"f{obj!r}"
    if isinstance(obj, str):
        return "s" + json.dumps(obj, ensure_ascii=True)
    if isinstance(obj, (datetime.datetime, datetime.date)):
        return f"t{type(obj).__name__}:{obj.isoformat()}"
    if isinstance(obj, bytes):
        return "x" + obj.hex()
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(_canonical(v) for v in obj) + "]"
    if isinstance(obj, (set, frozenset)):
        return "<" + ",".join(sorted(_canonical(v) for v in obj)) + ">"
    if isinstance(obj, dict):
        return "{" + ",".join(sorted(f"{_canonical(k)}:{_canonical(v)}" for k, v in obj.items())) + "}"
    raise ClaimsHashError(f"cannot canonicalise a {type(obj).__name__}")


def _claims_sort_key(entry: Any) -> tuple[str, str]:
    """The canonical text of an entry's claim_id, then of the whole entry. An entry that is not a mapping or has no
    claim_id sorts after the rest. Text compares with text, so the sort never mixes types."""
    cid = _canonical(entry["claim_id"]) if isinstance(entry, dict) and "claim_id" in entry else "~"
    return cid, _canonical(entry)


def _claims_sorted(doc: Any) -> Any:
    """`doc` with its top-level `claims` list in claim_id order, so reordering the claims is not a content change. A
    document whose `claims` is missing or not a list is left as it is. Any list gets an order, and a missing, non-string
    or repeated claim_id, or an entry that is not a mapping, never raises."""
    if not isinstance(doc, dict) or not isinstance(doc.get("claims"), list):
        return doc
    return {**doc, "claims": sorted(doc["claims"], key=_claims_sort_key)}


def claims_content_sha256(raw: bytes, sort: bool = True) -> str:
    """The content hash of claims.yaml bytes. Raises ClaimsHashError when they do not parse. With `sort` false the claims
    keep their order, which is the hash the gate computed before the claims were sorted by claim_id."""
    raw_digest = hashlib.sha256(raw).digest()
    cache_key = (raw_digest, bool(sort))
    cached = _CONTENT_SHA_CACHE.get(cache_key)
    if cached is not None:
        _CONTENT_SHA_CACHE.move_to_end(cache_key)
        return cached
    try:
        text = raw.decode("utf-8")
        # Keep pure-Python BoundedSafeLoader parity on BOMs and '?' inside flow collections, where libyaml diverges.
        if "\ufeff" in text or ("?" in text and ("[" in text or "{" in text)):
            doc = yaml.load(text, Loader=BoundedSafeLoader)
        else:
            doc = bounded_load(text)
        digest = hashlib.sha256(_canonical(_claims_sorted(doc) if sort else doc).encode("utf-8")).hexdigest()
    except ClaimsHashError:
        raise
    except Exception as exc:
        raise ClaimsHashError(f"claims.yaml cannot be parsed for its content hash: {type(exc).__name__}: {exc}") from exc
    _CONTENT_SHA_CACHE[cache_key] = digest
    if len(_CONTENT_SHA_CACHE) > _CONTENT_SHA_CACHE_MAXSIZE:
        _CONTENT_SHA_CACHE.popitem(last=False)
    return digest


def claims_doc_is_current(doc: dict[str, Any], claims_raw: bytes) -> bool:
    """Content-hash freshness check against primary ``claims.yaml`` bytes."""
    content = doc.get("claims_content_sha256")
    if isinstance(content, str) and _HEX64_RE.fullmatch(content):
        try:
            return claims_content_sha256(claims_raw) == content
        except ClaimsHashError:
            return False
    return doc.get("claims_sha256") == hashlib.sha256(claims_raw).hexdigest()
