"""Concept card loader, strict validator, and Registry record adapters (`concepts/<slug>.yaml`)."""

from __future__ import annotations

from functools import lru_cache
import json
import os
from pathlib import Path
import re
import stat
from typing import Any
import unicodedata

from jsonschema import Draft202012Validator
import yaml

from a4b.yaml_bounds import AliasUsed, BoundedSafeLoader, IntTooLong, YamlTooDeep

MAX_CONCEPT_FILE_BYTES = 5_000_000
SHORT_CONCEPT_TOKEN_MAX_LEN = 4
CONCEPT_STATUSES = frozenset({"proposed", "accepted", "deprecated"})
CONCEPT_ID_RE = re.compile(r"^CONCEPT:([A-Z0-9][A-Z0-9_.-]{1,39})$")
DEF_ID_RE = re.compile(r"^DEF:[A-Za-z0-9_.-]{1,40}$")
SIG_ID_RE = re.compile(r"^SIG:[A-Za-z0-9_.-]{1,40}$")
_GRANDFATHERED_SEED_FILE = "mtor_atf4_stress.yaml"
_GRANDFATHERED_SEED_ID = "CONCEPT:ATF4_STRESS_AXIS"
_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Zl", "Zp", "Cn"})

CONCEPT_SYNONYM_BLOCKLIST = frozenset({
    "control",
    "controls",
    "wt",
    "wild type",
    "wildtype",
    "vehicle",
    "mock",
    "empty vector",
    "scramble",
    "scrambled",
    "non target",
    "baseline",
    "normal",
    "healthy",
    "untreated",
    "placebo",
    "sham",
    "sample",
    "samples",
    "group",
    "group 1",
    "group 2",
    "model",
    "treatment",
    "cells",
    "mice",
    "patients",
    "other",
    "unknown",
    "none",
    "null",
    "na",
    "n/a",
})


class ConceptCardError(ValueError):
    """Raised when a concept card file fails YAML, schema, naming, or collision validation."""


def has_forbidden_chars(text: str, *, allow_newlines: bool = False) -> bool:
    """Return True if `text` contains control, tab, CR, or bidi/format Unicode characters."""
    for ch in text:
        if ch == "\n":
            if not allow_newlines:
                return True
            continue
        if ch in ("\r", "\t"):
            return True
        cp = ord(ch)
        if cp < 32 or cp == 127:
            return True
        if unicodedata.category(ch) in _FORBIDDEN_CATEGORIES:
            return True
    return False


def normalize_concept_label(label: str) -> str:
    """Canonical NFKC/casefolded/separator-normalized form for concept name & synonym matching."""
    text = unicodedata.normalize("NFKC", label).strip()
    if text.startswith("UNRESOLVED:"):
        text = text[len("UNRESOLVED:"):].strip()
    text = text.casefold()
    text = re.sub(r"[\u2010-\u2015/_-]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def is_concept_blocklisted_or_short(label: str) -> bool:
    """Return True for empty, <=4-char, or generic blocklisted concept names/synonyms."""
    clean = label.strip()
    if len(clean) <= SHORT_CONCEPT_TOKEN_MAX_LEN:
        return True
    norm = normalize_concept_label(clean)
    if len(norm) <= SHORT_CONCEPT_TOKEN_MAX_LEN:
        return True
    return norm in CONCEPT_SYNONYM_BLOCKLIST or norm.replace(" ", "") in CONCEPT_SYNONYM_BLOCKLIST


def _edit_distance_1(a: str, b: str) -> bool:
    if a == b:
        return False
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        return sum(ca != cb for ca, cb in zip(a, b)) == 1
    if la > lb:
        a, b = b, a
        la, lb = lb, la
    i = j = diffs = 0
    while i < la and j < lb:
        if a[i] == b[j]:
            i += 1
            j += 1
        else:
            diffs += 1
            if diffs > 1:
                return False
            j += 1
    return True


@lru_cache(maxsize=8)
def _concept_card_validator(schema_path_str: str) -> Draft202012Validator:
    raw = json.loads(Path(schema_path_str).read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(raw)
    return Draft202012Validator(raw)


def _schema_path(repo_root: Path | None = None) -> Path:
    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(repo_root / "schema" / "concept_card.schema.json")
    candidates.append(Path(__file__).resolve().parents[2] / "schema" / "concept_card.schema.json")
    cwd = Path.cwd().resolve()
    for base in (cwd, *cwd.parents):
        candidates.append(base / "schema" / "concept_card.schema.json")
    for cand in candidates:
        if cand.is_file():
            return cand
    return candidates[0]


def _is_grandfathered_seed(doc: dict[str, Any], filename: str | None) -> bool:
    cid = doc.get("concept_id")
    if cid != _GRANDFATHERED_SEED_ID:
        return False
    if filename is not None and filename not in (_GRANDFATHERED_SEED_FILE, "atf4_stress_axis.yaml"):
        return False
    return bool(doc.get("seed_grandfathered") or ("summary" in doc and "short_definition" not in doc))


def _check_strings_clean(val: Any, where: str, *, allow_newlines_in: frozenset[str] = frozenset()) -> None:
    if isinstance(val, str):
        allow_nl = where.rsplit(".", 1)[-1] in allow_newlines_in
        if has_forbidden_chars(val, allow_newlines=allow_nl):
            raise ConceptCardError(f"{where} contains forbidden control, tab, CR, or format characters")
    elif isinstance(val, list):
        for idx, item in enumerate(val):
            _check_strings_clean(item, f"{where}[{idx}]", allow_newlines_in=allow_newlines_in)
    elif isinstance(val, dict):
        for k, v in val.items():
            if not isinstance(k, str) or has_forbidden_chars(k, allow_newlines=False):
                raise ConceptCardError(f"{where}: invalid key {k!r}")
            _check_strings_clean(v, f"{where}.{k}", allow_newlines_in=allow_newlines_in)


def validate_concept_card(
    doc: Any,
    *,
    filename: str | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Validate one parsed concept card mapping and return its normalized representation."""
    label = filename or "<concept_card>"
    if not isinstance(doc, dict):
        raise ConceptCardError(f"{label}: concept card must be a YAML mapping")
    _check_strings_clean(doc, label, allow_newlines_in=frozenset({"short_definition", "falsification_criterion", "directional_expectations", "summary"}))

    cid = doc.get("concept_id")
    if not isinstance(cid, str) or not CONCEPT_ID_RE.fullmatch(cid):
        raise ConceptCardError(f"{label}: concept_id {cid!r} must match ^CONCEPT:[A-Z0-9][A-Z0-9_.-]{{1,39}}$")
    slug = cid.split(":", 1)[1].lower()
    expected_filename = f"{slug}.yaml"

    grandfathered = _is_grandfathered_seed(doc, filename)
    if filename is not None and filename != expected_filename and not (grandfathered and filename == _GRANDFATHERED_SEED_FILE):
        raise ConceptCardError(
            f"{label}: filename {filename!r} must match concept_id {cid!r} ({expected_filename!r})"
        )

    if grandfathered:
        normalized_doc: dict[str, Any] = dict(doc)
        if "short_definition" not in normalized_doc:
            summary = normalized_doc.pop("summary", None)
            if not isinstance(summary, str) or not summary.strip():
                raise ConceptCardError(f"{label}: grandfathered seed card requires summary or short_definition")
            normalized_doc["short_definition"] = summary.strip()
        normalized_doc.setdefault("status", "accepted")
        normalized_doc.setdefault(
            "source",
            {
                "citation": "Grandfathered operationalized ATF4/ISR transcriptional program.",
                "identifier_type": "pmid",
                "identifier": "00000000",
                "year": 2026,
            },
        )
        normalized_doc.setdefault(
            "provenance",
            {
                "proposed_in_paper": "seed",
                "proposed_by": "seed",
                "proposal_issue": 0,
                "created_at": "2026-12-01",
            },
        )
        normalized_doc.pop("seed_grandfathered", None)
        schema_target = normalized_doc
    else:
        schema_target = doc

    validator = _concept_card_validator(str(_schema_path(repo_root)))
    errors = sorted(validator.iter_errors(schema_target), key=lambda err: list(err.absolute_path))
    if errors:
        first = errors[0]
        loc = ".".join(str(p) for p in first.absolute_path) or "$"
        raise ConceptCardError(f"{label}: schema validation failed at {loc}: {first.message}")

    name = str(schema_target["name"]).strip()
    if is_concept_blocklisted_or_short(name):
        raise ConceptCardError(f"{label}: name {name!r} is blocklisted or <= {SHORT_CONCEPT_TOKEN_MAX_LEN} chars")

    syns = [str(s).strip() for s in (schema_target.get("synonyms") or [])]
    seen_syns: set[str] = set()
    norm_name = normalize_concept_label(name)
    for syn in syns:
        if is_concept_blocklisted_or_short(syn):
            raise ConceptCardError(f"{label}: synonym {syn!r} is blocklisted or <= {SHORT_CONCEPT_TOKEN_MAX_LEN} chars")
        norm_syn = normalize_concept_label(syn)
        if norm_syn == norm_name:
            raise ConceptCardError(f"{label}: synonym {syn!r} duplicates primary name {name!r}")
        if norm_syn in seen_syns:
            raise ConceptCardError(f"{label}: duplicate synonym {syn!r}")
        seen_syns.add(norm_syn)

    status = str(schema_target["status"])
    superseded_by = schema_target.get("superseded_by")
    if status == "deprecated" and superseded_by == cid:
        raise ConceptCardError(f"{label}: superseded_by cannot point to itself ({cid!r})")

    raw_src = schema_target.get("source")
    sources = raw_src if isinstance(raw_src, list) else ([raw_src] if isinstance(raw_src, dict) else [])
    if grandfathered and "source" not in doc:
        sources = []

    raw_prov = schema_target.get("provenance") if not (grandfathered and "provenance" not in doc) else None

    return {
        "concept_id": cid,
        "slug": slug,
        "filename": filename or expected_filename,
        "name": name,
        "short_definition": str(schema_target["short_definition"]).strip(),
        "status": status,
        "superseded_by": superseded_by,
        "source": sources[0] if len(sources) == 1 and not isinstance(raw_src, list) else sources,
        "sources": sources,
        "synonyms": syns,
        "applicable_modalities": list(schema_target.get("applicable_modalities") or []),
        "testable_definition": dict(schema_target["testable_definition"]) if schema_target.get("testable_definition") else None,
        "definitions": [dict(d) for d in (schema_target.get("definitions") or [])],
        "provenance": dict(raw_prov) if isinstance(raw_prov, dict) else None,
        "grandfathered": grandfathered,
    }


def read_concept_card_file(path: Path, *, repo_root: Path | None = None) -> dict[str, Any]:
    """Load and strictly validate a single `concepts/<slug>.yaml` file using `_NoAliasLoader` bounds."""
    name = path.name
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise ConceptCardError(f"concept card file not found: {name}") from exc
    except OSError as exc:
        raise ConceptCardError(f"cannot stat concept card {name}: {type(exc).__name__}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ConceptCardError(f"{name}: concept card must be a regular file, not a symlink")
    if st.st_size > MAX_CONCEPT_FILE_BYTES:
        raise ConceptCardError(f"{name}: exceeds {MAX_CONCEPT_FILE_BYTES}-byte size limit")
    try:
        raw = path.read_text(encoding="utf-8")
        doc = yaml.load(raw, Loader=BoundedSafeLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError, AliasUsed, YamlTooDeep, IntTooLong, RecursionError, ValueError) as exc:
        raise ConceptCardError(f"{name}: invalid YAML: {exc}") from exc
    return validate_concept_card(doc, filename=name, repo_root=repo_root)


def load_concept_cards(concepts_dir: Path, *, repo_root: Path | None = None) -> list[dict[str, Any]]:
    """Load and validate all `*.yaml` files in `concepts_dir`, enforcing cross-card uniqueness and edit-distance guards."""
    if not concepts_dir.exists():
        return []
    if not concepts_dir.is_dir():
        raise ConceptCardError(f"concepts path is not a directory: {concepts_dir}")

    cards: list[dict[str, Any]] = []
    seen_ids: dict[str, str] = {}
    seen_names: dict[str, str] = {}
    seen_labels: dict[str, str] = {}

    effective_repo_root = repo_root
    if effective_repo_root is None:
        parent = concepts_dir.resolve().parent
        if (parent / "schema" / "concept_card.schema.json").is_file():
            effective_repo_root = parent

    for path in sorted(concepts_dir.glob("*.yaml")):
        card = read_concept_card_file(path, repo_root=effective_repo_root)
        cid = card["concept_id"]
        if cid in seen_ids:
            raise ConceptCardError(f"{path.name}: duplicate concept_id {cid!r} (already in {seen_ids[cid]})")
        seen_ids[cid] = path.name

        norm_name = normalize_concept_label(card["name"])
        if norm_name in seen_names:
            raise ConceptCardError(
                f"{path.name}: duplicate concept name {card['name']!r} (already in {seen_names[norm_name]})"
            )
        seen_names[norm_name] = path.name

        card_labels = [(norm_name, card["name"])] + [
            (normalize_concept_label(s), s) for s in card["synonyms"]
        ]
        for norm_lbl, raw_lbl in card_labels:
            if norm_lbl in seen_labels:
                raise ConceptCardError(
                    f"{path.name}: label {raw_lbl!r} collides with {seen_labels[norm_lbl]} ({norm_lbl!r})"
                )
            for other_norm, other_owner in seen_labels.items():
                if _edit_distance_1(norm_lbl, other_norm):
                    raise ConceptCardError(
                        f"{path.name}: label {raw_lbl!r} is edit-distance 1 from {other_norm!r} in {other_owner}"
                    )
        for norm_lbl, _ in card_labels:
            seen_labels[norm_lbl] = cid

        cards.append(card)

    for card in cards:
        sup = card.get("superseded_by")
        if sup and sup not in seen_ids:
            raise ConceptCardError(
                f"{card['filename']}: superseded_by {sup!r} does not match any loaded concept card"
            )

    return cards


def concept_cards_to_registry_data(
    cards: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Split validated cards into `(accepted_terms, operationalize_relations, proposed_cards, deprecated_cards)`."""
    accepted_terms: list[dict[str, Any]] = []
    relations: list[dict[str, Any]] = []
    proposed: list[dict[str, Any]] = []
    deprecated: list[dict[str, Any]] = []
    for card in cards:
        status = card["status"]
        if status == "accepted":
            accepted_terms.append({
                "id": card["concept_id"],
                "type": "concept",
                "name": card["name"],
                "synonyms": list(card["synonyms"]),
            })
            for d in card.get("definitions") or []:
                def_id = d.get("definition_id")
                if isinstance(def_id, str) and def_id:
                    relations.append({
                        "subject": def_id,
                        "predicate": "operationalizes",
                        "object": card["concept_id"],
                        "source": "a4b",
                    })
        elif status == "proposed":
            proposed.append(card)
        elif status == "deprecated":
            deprecated.append(card)
    return accepted_terms, relations, proposed, deprecated
