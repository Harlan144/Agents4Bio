"""Offline curated-database answer-key comparison (SIGNOR TSV vs Format 0.4 entry)."""

from __future__ import annotations

import csv
import io
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
import re
from typing import Any

import yaml

from a4b._common import (
    assert_no_symlink_components,
    normalise_chebi_id,
    read_regular_file,
)
from a4b.data_tables import (
    MAX_CLAIMS_YAML_BYTES,
    _read_regular_file_bounded,
)
from a4b.yaml_bounds import BoundedSafeLoader

SIGNOR_ATTRIBUTION = (
    "SIGNOR 3.0 (https://signor.uniroma2.it/), licensed under CC BY 4.0 "
    "(https://creativecommons.org/licenses/by/4.0/)."
)
MAX_SIGNOR_TSV_BYTES = 128 * 1024 * 1024
MAX_PAPER_YAML_BYTES = 1024 * 1024

REQUIRED_SIGNOR_COLUMNS: tuple[str, ...] = (
    "ENTITYA",
    "TYPEA",
    "IDA",
    "EFFECT",
    "MECHANISM",
    "PMID",
    "ENTITYB",
    "TYPEB",
    "IDB",
)

_UNIPROT_ISOFORM_RE = re.compile(r"^([A-Za-z0-9]{6,10})-\d+$")
_UNIPROT_ACC_RE = re.compile(r"^(?:[OPQ][0-9][A-Z0-9]{3}[0-9]|[A-NR-Z][0-9](?:[A-Z][A-Z0-9]{2}[0-9]){1,2})$", re.IGNORECASE)
_DIGITS_RE = re.compile(r"^[0-9]+$")
_INVERTING_ACTIONS = frozenset({"knockout", "knockdown"})
_PRESERVING_ACTIONS = frozenset({"overexpression", "treatment"})
_AMBIGUOUS_ACTIONS = frozenset({"mutation", "other"})
_UNDIRECTED_PREDICATES = frozenset({
    "binds",
    "component_of",
    "associated_with",
    "positively_associated_with",
    "negatively_associated_with",
    "not_associated_with",
    "differs_between",
})
_DIRECT_PREDICATES = frozenset({"binds", "modifies", "component_of"})
_GENE_KINDS = frozenset({"gene", "rna", "protein"})
_EXCLUDED_CLAIM_TYPES = frozenset({"open_question"})


class AnswerKeyError(ValueError):
    """Raised when curated answer-key TSV or paper entry inputs are missing, unsafe, or malformed."""


class _StrictAnswerKeyYamlLoader(BoundedSafeLoader):
    """Bounded SafeLoader that refuses duplicate or unhashable mapping keys."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        if isinstance(node, yaml.MappingNode):
            self.flatten_mapping(node)
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                if key in mapping:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        f"found duplicate key {key!r}",
                        key_node.start_mark,
                    )
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"unhashable mapping key {key_node.value!r}",
                    key_node.start_mark,
                ) from exc
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _read_regular_text(path: str | Path, max_bytes: int, label: str) -> str:
    p = Path(path)
    try:
        assert_no_symlink_components(p)
        raw = read_regular_file(p, max_bytes=max_bytes, label=label, os_module=os)
    except (OSError, ValueError) as exc:
        raise AnswerKeyError(f"{label}: {exc}") from exc
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AnswerKeyError(f"{label}: invalid UTF-8 text: {exc}") from exc


def _normalise_signor_effect(raw_effect: str) -> tuple[str, bool]:
    """Map SIGNOR EFFECT string to `(direction_class, is_undirected)`."""
    eff = " ".join(raw_effect.strip().lower().split())
    if not eff:
        raise AnswerKeyError("SIGNOR row has empty EFFECT")
    if eff == "form complex":
        return "complex", True
    if eff.startswith("up-regulates"):
        return "up", False
    if eff.startswith("down-regulates"):
        return "down", False
    if eff == "unknown":
        return "unknown", False
    raise AnswerKeyError(f"unsupported SIGNOR EFFECT {raw_effect!r}")


def _normalise_signor_direct(raw_direct: str) -> bool | None:
    val = raw_direct.strip().lower()
    if not val:
        return None
    if val in ("t", "true", "1", "yes"):
        return True
    if val in ("f", "false", "0", "no"):
        return False
    raise AnswerKeyError(f"invalid SIGNOR DIRECT flag {raw_direct!r}")


def _normalise_signor_tax_id(raw_tax: str) -> str | None:
    val = raw_tax.strip()
    if not val or val == "-1":
        return None
    if val.startswith("NCBITaxon:"):
        num = val.split(":", 1)[1]
        if num.isdigit():
            return f"NCBITaxon:{num}"
        raise AnswerKeyError(f"invalid SIGNOR TAX_ID {raw_tax!r}")
    if val.isdigit():
        return f"NCBITaxon:{val}"
    raise AnswerKeyError(f"invalid SIGNOR TAX_ID {raw_tax!r}")


def _strip_uniprot_isoform(acc: str) -> str:
    m = _UNIPROT_ISOFORM_RE.fullmatch(acc.strip())
    return m.group(1) if m else acc.strip()


def parse_signor_tsv(
    tsv_path: str | Path,
    *,
    max_bytes: int = MAX_SIGNOR_TSV_BYTES,
) -> list[dict[str, Any]]:
    """Parse a SIGNOR TSV file safely, failing loudly on symlinks, non-regular files, or malformed rows."""
    p = Path(tsv_path)
    text = _read_regular_text(p, max_bytes, f"SIGNOR TSV ({p})")
    if not text.strip():
        raise AnswerKeyError(f"SIGNOR TSV ({p}) is empty")
    if "\x00" in text:
        raise AnswerKeyError(f"SIGNOR TSV ({p}) contains NUL byte")

    reader = csv.reader(io.StringIO(text), delimiter="\t")
    try:
        header = next(reader)
    except StopIteration as exc:
        raise AnswerKeyError(f"SIGNOR TSV ({p}) has no header row") from exc
    except csv.Error as exc:
        raise AnswerKeyError(f"SIGNOR TSV ({p}): malformed TSV: {exc}") from exc

    clean_header = [col.strip() for col in header]
    if len(set(clean_header)) != len(clean_header):
        raise AnswerKeyError(f"SIGNOR TSV ({p}) contains duplicate column names")
    missing = [col for col in REQUIRED_SIGNOR_COLUMNS if col not in clean_header]
    if missing:
        raise AnswerKeyError(f"SIGNOR TSV ({p}) is missing required columns: {', '.join(missing)}")

    col_idx = {name: i for i, name in enumerate(clean_header)}
    expected_len = len(clean_header)
    rows: list[dict[str, Any]] = []

    try:
        for row_num, raw_cols in enumerate(reader, start=2):
            if not raw_cols or all(not c.strip() for c in raw_cols):
                continue
            if len(raw_cols) != expected_len:
                raise AnswerKeyError(
                    f"SIGNOR TSV ({p}) line {row_num}: expected {expected_len} columns, got {len(raw_cols)}"
                )

            def cell(col_name: str) -> str:
                idx = col_idx.get(col_name)
                return raw_cols[idx].strip() if idx is not None else ""

            id_a = cell("IDA")
            id_b = cell("IDB")
            if not id_a or not id_b:
                raise AnswerKeyError(f"SIGNOR TSV ({p}) line {row_num}: blank entity ID")
            entity_a = cell("ENTITYA") or id_a
            entity_b = cell("ENTITYB") or id_b

            effect_raw = cell("EFFECT")
            direction_class, is_undirected = _normalise_signor_effect(effect_raw)
            mechanism = " ".join(cell("MECHANISM").lower().split())
            direct = _normalise_signor_direct(cell("DIRECT"))
            tax_id = _normalise_signor_tax_id(cell("TAX_ID"))
            pmid = cell("PMID")
            signor_id = cell("SIGNOR_ID") or f"row:{row_num}"

            rows.append(
                {
                    "row_num": row_num,
                    "signor_id": signor_id,
                    "pmid": pmid,
                    "entity_a": {
                        "label": entity_a,
                        "type": cell("TYPEA").lower(),
                        "id": id_a,
                        "database": cell("DATABASEA"),
                    },
                    "entity_b": {
                        "label": entity_b,
                        "type": cell("TYPEB").lower(),
                        "id": id_b,
                        "database": cell("DATABASEB"),
                    },
                    "effect": effect_raw,
                    "direction_class": direction_class,
                    "is_undirected": is_undirected,
                    "mechanism": mechanism,
                    "residue": cell("RESIDUE"),
                    "tax_id": tax_id,
                    "direct": direct,
                    "sentence": cell("SENTENCE"),
                }
            )
    except csv.Error as exc:
        raise AnswerKeyError(f"SIGNOR TSV ({p}): malformed TSV: {exc}") from exc

    if not rows:
        raise AnswerKeyError(f"SIGNOR TSV ({p}) contains no interaction rows")
    return rows


def load_format_04_entry(entry_dir: str | Path) -> dict[str, Any]:
    """Load Format 0.4 `paper.yaml` and `claims.yaml` safely without following symlinks or YAML aliases."""
    edir = Path(entry_dir)
    try:
        assert_no_symlink_components(edir)
    except ValueError as exc:
        raise AnswerKeyError(f"entry directory ({edir}): {exc}") from exc
    if not edir.is_dir():
        raise AnswerKeyError(f"entry directory is missing or not a directory: {edir}")

    docs: dict[str, dict[str, Any]] = {}
    for name, cap in (("paper", MAX_PAPER_YAML_BYTES), ("claims", MAX_CLAIMS_YAML_BYTES)):
        fpath = edir / f"{name}.yaml"
        try:
            assert_no_symlink_components(fpath)
            raw = _read_regular_file_bounded(fpath, cap, f"{name}.yaml")
            text = raw.decode("utf-8")
            doc = yaml.load(text, Loader=_StrictAnswerKeyYamlLoader)
        except (OSError, ValueError, UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
            raise AnswerKeyError(f"{fpath}: {exc}") from exc
        if not isinstance(doc, dict):
            raise AnswerKeyError(f"{fpath}: expected YAML mapping, got {type(doc).__name__}")
        if doc.get("schema_version") != "0.4":
            raise AnswerKeyError(
                f"{fpath}: expected schema_version '0.4', got {doc.get('schema_version')!r}"
            )
        docs[name] = doc

    paper_id = docs["paper"].get("paper_id")
    claims_paper_id = docs["claims"].get("paper_id")
    if not isinstance(paper_id, str) or not paper_id.strip():
        raise AnswerKeyError(f"{edir / 'paper.yaml'}: missing non-empty paper_id")
    if paper_id != claims_paper_id:
        raise AnswerKeyError(
            f"{edir}: paper_id mismatch between paper.yaml ({paper_id!r}) and claims.yaml ({claims_paper_id!r})"
        )
    if not isinstance(docs["claims"].get("claims"), list):
        raise AnswerKeyError(f"{edir / 'claims.yaml'}: missing 'claims' list")
    return docs


def _build_id_map(id_map: Mapping[str, str | Iterable[str]] | None) -> dict[str, tuple[str, ...]]:
    out: dict[str, list[str]] = {}
    if not id_map:
        return {}
    for raw_key, raw_val in id_map.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise AnswerKeyError(f"id_map contains empty key {raw_key!r}")
        key = raw_key.strip().casefold()
        if isinstance(raw_val, str):
            vals = [raw_val.strip()] if raw_val.strip() else []
        elif isinstance(raw_val, Iterable):
            vals = [str(v).strip() for v in raw_val if str(v).strip()]
        else:
            raise AnswerKeyError(f"id_map[{raw_key!r}] must be a string or iterable of strings")
        if not vals:
            raise AnswerKeyError(f"id_map[{raw_key!r}] has no non-empty target IDs")
        out.setdefault(key, []).extend(vals)
    return {k: tuple(dict.fromkeys(v)) for k, v in out.items()}


class _EntityNormalizer:
    """Resolve SIGNOR and Format 0.4 entity IDs onto shared canonical identifier sets."""

    def __init__(
        self,
        *,
        reg: Any = None,
        id_map: Mapping[str, str | Iterable[str]] | None = None,
        use_orthologs: bool = True,
    ) -> None:
        self._reg = reg
        self._id_map = _build_id_map(id_map)
        self._use_orthologs = use_orthologs
        self._uniprot_cache: dict[tuple[str, str | None], tuple[str, ...]] = {}
        self._ortholog_cache: dict[str, tuple[str, ...]] = {}
        self._seed_uniprot: dict[str, list[tuple[str, str | None]]] = {}
        if reg is not None:
            for tid, term in (getattr(reg, "_seed", {}) or {}).items():
                if term.get("type") != "gene":
                    continue
                taxon = term.get("taxon")
                for syn in term.get("synonyms", ()):
                    if isinstance(syn, str) and syn.lower().startswith("uniprot:"):
                        acc = syn.split(":", 1)[1].strip().lower()
                        self._seed_uniprot.setdefault(acc, []).append((str(tid), taxon))

    def _ortholog_ids(self, gene_id: str) -> tuple[str, ...]:
        if not self._use_orthologs or self._reg is None:
            return ()
        cached = self._ortholog_cache.get(gene_id)
        if cached is not None:
            return cached
        orths: list[str] = []
        orth_fn = getattr(self._reg, "orthologs_of", None)
        if callable(orth_fn) and getattr(self._reg, "_db", None) is not None:
            for rec in orth_fn(gene_id):
                if rec.get("relation_type") != "one2one":
                    continue
                target = rec.get("target") or rec.get("human_gene") or rec.get("gene")
                if isinstance(target, str) and target and target != gene_id:
                    orths.append(target)
        res = tuple(dict.fromkeys(orths))
        self._ortholog_cache[gene_id] = res
        return res

    def _expand_gene_id(self, gene_id: str) -> set[str]:
        keys = {gene_id.upper()}
        for mapped in self._id_map.get(gene_id.casefold(), ()):
            keys.add(mapped.upper())
        for orth in self._ortholog_ids(gene_id):
            keys.add(orth.upper())
        if self._reg is not None:
            term = self._reg.get(gene_id)
            if isinstance(term, dict):
                for syn in term.get("synonyms", ()):
                    if isinstance(syn, str) and syn.lower().startswith("uniprot:"):
                        acc = _strip_uniprot_isoform(syn.split(":", 1)[1])
                        keys.add(f"UNIPROT:{acc.upper()}")
        return keys

    def _resolve_uniprot(self, acc: str, tax_id: str | None) -> tuple[str, ...]:
        base = _strip_uniprot_isoform(acc).lower()
        cache_key = (base, tax_id)
        if cache_key in self._uniprot_cache:
            return self._uniprot_cache[cache_key]

        hits: list[str] = []
        for candidate_key in (f"uniprot:{base}", base):
            for mapped in self._id_map.get(candidate_key, ()):
                hits.append(mapped)

        if self._reg is not None:
            db = getattr(self._reg, "_db", None)
            if db is not None:
                rows = db.execute(
                    "SELECT DISTINCT t.id, t.taxon FROM keys k JOIN terms t ON t.seq = k.seq "
                    "WHERE k.key = ? AND t.type = 'gene'",
                    (f"uniprot:{base}",),
                ).fetchall()
                if tax_id:
                    exact_tax = [str(tid) for tid, ttax in rows if ttax == tax_id]
                    if exact_tax:
                        hits.extend(exact_tax)
                    else:
                        hits.extend(str(tid) for tid, _ in rows)
                else:
                    hits.extend(str(tid) for tid, _ in rows)
            for tid, ttax in self._seed_uniprot.get(base, ()):
                if tax_id is None or ttax is None or ttax == tax_id:
                    hits.append(tid)

        res = tuple(dict.fromkeys(hits))
        self._uniprot_cache[cache_key] = res
        return res

    def signor_keys(self, ent: dict[str, str], tax_id: str | None) -> frozenset[str]:
        raw_id = ent["id"].strip()
        db = ent["database"].strip().upper()
        keys: set[str] = set()

        for candidate in (raw_id, f"{db}:{raw_id}" if db else ""):
            if candidate:
                for mapped in self._id_map.get(candidate.casefold(), ()):
                    keys.update(self._expand_gene_id(mapped))

        if db == "UNIPROT" or (ent["type"] == "protein" and _UNIPROT_ACC_RE.fullmatch(_strip_uniprot_isoform(raw_id))):
            base = _strip_uniprot_isoform(raw_id).upper()
            keys.add(f"UNIPROT:{base}")
            for gid in self._resolve_uniprot(base, tax_id):
                keys.update(self._expand_gene_id(gid))
        elif db == "CHEBI" or raw_id.upper().startswith(("CHEBI:", "CHEBI_")):
            chebi = normalise_chebi_id(raw_id)
            if chebi is None and db == "CHEBI" and _DIGITS_RE.fullmatch(raw_id):
                chebi = f"CHEBI:{raw_id}"
            keys.add(chebi or raw_id.upper())
        elif db == "SIGNOR" or raw_id.upper().startswith("SIGNOR-"):
            norm = raw_id.upper() if raw_id.upper().startswith("SIGNOR-") else f"SIGNOR:{raw_id.upper()}"
            keys.add(norm)
        else:
            keys.add(f"{db}:{raw_id.upper()}" if db else raw_id.upper())
        return frozenset(keys)

    def claim_keys(self, ent: dict[str, Any]) -> frozenset[str]:
        keys: set[str] = set()
        raw_id = ent.get("id")
        kind = str(ent.get("kind") or "")
        if isinstance(raw_id, str) and raw_id.strip():
            cid = raw_id.strip()
            if kind in _GENE_KINDS:
                if _UNIPROT_ACC_RE.fullmatch(_strip_uniprot_isoform(cid)):
                    base = _strip_uniprot_isoform(cid).upper()
                    keys.add(f"UNIPROT:{base}")
                    for gid in self._resolve_uniprot(base, ent.get("taxon")):
                        keys.update(self._expand_gene_id(gid))
                else:
                    keys.update(self._expand_gene_id(cid))
            elif kind == "chemical":
                keys.add(normalise_chebi_id(cid) or cid.upper())
            else:
                keys.add(cid.upper())
                for mapped in self._id_map.get(cid.casefold(), ()):
                    keys.add(mapped.upper())
            return frozenset(keys)

        label = str(ent.get("label") or "").strip()
        if label:
            for mapped in self._id_map.get(label.casefold(), ()):
                keys.update(self._expand_gene_id(mapped))
            if not keys:
                keys.add(f"UNRESOLVED:{' '.join(label.split()).casefold()}")
        return frozenset(keys)


def _normalise_claim_for_answer_key(claim: Any, idx: int, norm: _EntityNormalizer) -> dict[str, Any] | None:
    if not isinstance(claim, Mapping):
        raise AnswerKeyError(f"claims[{idx}] must be a mapping, got {type(claim).__name__}")
    if claim.get("claim_kind") == "method_performance":
        return None
    if claim.get("claim_type") in _EXCLUDED_CLAIM_TYPES:
        return None

    subj = claim.get("subject")
    obj = claim.get("object")
    if not isinstance(subj, dict) or not isinstance(obj, dict):
        raise AnswerKeyError(f"claims[{idx}] must have mapping subject and object")

    action: str | None = None
    if "action" in subj:
        raw_action = subj.get("action")
        if not isinstance(raw_action, str) or not raw_action.strip():
            raise AnswerKeyError(f"claims[{idx}].subject has empty action")
        action = raw_action.strip().lower()
        subj_ent = subj.get("entity")
        if not isinstance(subj_ent, dict):
            raise AnswerKeyError(f"claims[{idx}].subject.entity must be a mapping")
    else:
        subj_ent = subj

    obj_ent = obj.get("measures") if (obj.get("kind") == "measured_outcome" and isinstance(obj.get("measures"), dict)) else obj

    predicate = str(claim.get("predicate") or "").strip().lower()
    raw_dir = str(claim.get("direction") or "").strip().lower()
    if not predicate:
        raise AnswerKeyError(f"claims[{idx}] is missing predicate")

    is_undirected = predicate in _UNDIRECTED_PREDICATES and action is None
    if predicate in ("binds", "component_of"):
        if raw_dir in ("present", ""):
            direction_class = "complex"
        elif raw_dir == "absent":
            direction_class = "null"
        else:
            direction_class = raw_dir
    elif predicate == "modifies" and raw_dir in ("present", ""):
        direction_class = "unknown"
    else:
        sign = 0
        if raw_dir in ("increase", "increases", "up") or (not raw_dir and predicate in ("increases", "positively_associated_with")):
            sign = 1
        elif raw_dir in ("decrease", "decreases", "down") or (not raw_dir and predicate in ("decreases", "negatively_associated_with")):
            sign = -1
        elif raw_dir == "null" or predicate in ("no_effect_on", "not_associated_with"):
            sign = 0
        else:
            sign = 99

        if sign == 0:
            direction_class = "null"
        elif sign in (1, -1):
            if action in _INVERTING_ACTIONS:
                direction_class = "down" if sign == 1 else "up"
            elif action in _AMBIGUOUS_ACTIONS:
                direction_class = "unknown"
            elif action is None or action in _PRESERVING_ACTIONS:
                direction_class = "up" if sign == 1 else "down"
            else:
                direction_class = "unknown"
        else:
            direction_class = "unknown"

    claim_direct: bool | None = True if predicate in _DIRECT_PREDICATES else None
    return {
        "idx": idx,
        "claim_id": str(claim.get("claim_id") or f"claims[{idx}]"),
        "predicate": predicate,
        "raw_direction": raw_dir,
        "action": action,
        "direction_class": direction_class,
        "is_undirected": is_undirected,
        "direct": claim_direct,
        "subject_keys": norm.claim_keys(subj_ent),
        "object_keys": norm.claim_keys(obj_ent),
        "subject_label": str(subj_ent.get("label") or ""),
        "object_label": str(obj_ent.get("label") or ""),
    }


def _directions_compatible(curated_dir: str, entry_dir: str) -> tuple[bool, str | None]:
    if curated_dir == "unknown" and entry_dir == "unknown":
        return False, "unspecified_direction"
    if curated_dir == "unknown" or entry_dir == "unknown":
        return False, f"{curated_dir}_vs_{entry_dir}"
    if curated_dir == entry_dir:
        return True, None
    if curated_dir in ("up", "down") and entry_dir in ("up", "down"):
        return False, "opposite_sign"
    if curated_dir == "null" or entry_dir == "null":
        return False, "null_vs_signed"
    return False, f"{curated_dir}_vs_{entry_dir}"


def _directness_status(curated_direct: bool | None, claim_direct: bool | None) -> str:
    if curated_direct is None or claim_direct is None:
        return "unspecified"
    if curated_direct == claim_direct:
        return "direct_match" if curated_direct else "indirect_match"
    return "direct_vs_indirect"


def compare_entry_with_signor(
    entry_dir: str | Path,
    signor_tsv_path: str | Path,
    *,
    reg: Any = None,
    id_map: Mapping[str, str | Iterable[str]] | None = None,
    pmid: str | None = None,
    filter_by_entry_pmid: bool = False,
    use_orthologs: bool = True,
    require_direct_match: bool = False,
) -> dict[str, Any]:
    """Compare a Format 0.4 entry against SIGNOR TSV interactions and report recall/omission counts."""
    docs = load_format_04_entry(entry_dir)
    paper_doc = docs["paper"]
    claims_doc = docs["claims"]

    entry_pmid = str(paper_doc.get("pmid") or "").strip()
    target_pmid = pmid.strip() if isinstance(pmid, str) and pmid.strip() else entry_pmid
    if not target_pmid:
        raise AnswerKeyError(f"{Path(entry_dir) / 'paper.yaml'}: missing pmid and no explicit pmid provided")
    if pmid and entry_pmid and pmid.strip() != entry_pmid:
        raise AnswerKeyError(
            f"PMID mismatch: paper.yaml states {entry_pmid!r}, caller passed {pmid.strip()!r}"
        )

    all_signor_rows = parse_signor_tsv(signor_tsv_path)
    if filter_by_entry_pmid:
        signor_rows = [r for r in all_signor_rows if r["pmid"] == target_pmid]
    else:
        bad_pmids = sorted({r["pmid"] for r in all_signor_rows if r["pmid"] != target_pmid})
        if bad_pmids:
            raise AnswerKeyError(
                f"PMID mismatch: entry has PMID {target_pmid!r}, SIGNOR TSV contains PMID(s) {', '.join(repr(x) for x in bad_pmids[:5])}"
            )
        signor_rows = all_signor_rows

    norm = _EntityNormalizer(reg=reg, id_map=id_map, use_orthologs=use_orthologs)

    curated_items: list[dict[str, Any]] = []
    for c_idx, row in enumerate(signor_rows):
        curated_items.append(
            {
                "idx": c_idx,
                "row": row,
                "a_keys": norm.signor_keys(row["entity_a"], row["tax_id"]),
                "b_keys": norm.signor_keys(row["entity_b"], row["tax_id"]),
            }
        )

    entry_items: list[dict[str, Any]] = []
    excluded_non_biological = 0
    for idx, raw_claim in enumerate(claims_doc["claims"]):
        norm_claim = _normalise_claim_for_answer_key(raw_claim, idx, norm)
        if norm_claim is None:
            excluded_non_biological += 1
            continue
        entry_items.append(norm_claim)

    candidates: list[tuple[tuple[Any, ...], dict[str, Any], dict[str, Any], bool, str | None, str]] = []
    for c in curated_items:
        c_row = c["row"]
        for e in entry_items:
            forward_hit = bool(c["a_keys"] & e["subject_keys"]) and bool(c["b_keys"] & e["object_keys"])
            undirected_allowed = c_row["is_undirected"] or e["is_undirected"]
            reverse_hit = undirected_allowed and bool(c["a_keys"] & e["object_keys"]) and bool(c["b_keys"] & e["subject_keys"])
            if not (forward_hit or reverse_hit):
                continue

            dir_ok, mismatch_reason = _directions_compatible(c_row["direction_class"], e["direction_class"])
            dir_status = _directness_status(c_row["direct"], e["direct"])
            if require_direct_match and dir_status == "direct_vs_indirect":
                dir_ok = False
                mismatch_reason = "direct_vs_indirect"

            rank = (
                0 if dir_ok else 1,
                0 if forward_hit else 1,
                0 if dir_status in ("direct_match", "indirect_match") else 1,
                c["idx"],
                e["idx"],
            )
            candidates.append((rank, c, e, dir_ok, mismatch_reason, dir_status))

    candidates.sort(key=lambda item: item[0])

    curated_used: set[int] = set()
    entry_used: set[int] = set()
    matched: list[dict[str, Any]] = []
    direction_mismatch: list[dict[str, Any]] = []

    for _, c, e, dir_ok, mismatch_reason, dir_status in candidates:
        if c["idx"] in curated_used or e["idx"] in entry_used:
            continue
        curated_used.add(c["idx"])
        entry_used.add(e["idx"])
        c_row = c["row"]
        record = {
            "signor_id": c_row["signor_id"],
            "claim_id": e["claim_id"],
            "entity_a": c_row["entity_a"]["label"],
            "entity_b": c_row["entity_b"]["label"],
            "curated_effect": c_row["effect"],
            "curated_direction": c_row["direction_class"],
            "entry_predicate": e["predicate"],
            "entry_direction": e["direction_class"],
            "directness_status": dir_status,
            "mechanism": c_row["mechanism"],
            "residue": c_row["residue"],
        }
        if dir_ok:
            matched.append(record)
        else:
            record["mismatch_reason"] = mismatch_reason
            direction_mismatch.append(record)

    curated_only_missed = [
        {
            "signor_id": c["row"]["signor_id"],
            "entity_a": c["row"]["entity_a"]["label"],
            "entity_b": c["row"]["entity_b"]["label"],
            "effect": c["row"]["effect"],
            "direction_class": c["row"]["direction_class"],
            "mechanism": c["row"]["mechanism"],
            "residue": c["row"]["residue"],
            "direct": c["row"]["direct"],
        }
        for c in curated_items
        if c["idx"] not in curated_used
    ]

    entry_only = [
        {
            "claim_id": e["claim_id"],
            "subject": e["subject_label"],
            "predicate": e["predicate"],
            "object": e["object_label"],
            "direction_class": e["direction_class"],
        }
        for e in entry_items
        if e["idx"] not in entry_used
    ]

    curated_total = len(curated_items)
    entry_total = len(entry_items)
    n_matched = len(matched)
    n_dir_mismatch = len(direction_mismatch)
    n_missed = len(curated_only_missed)
    n_entry_only = len(entry_only)

    recall = (n_matched / curated_total) if curated_total else None
    omission_rate = (n_missed / curated_total) if curated_total else None
    curated_precision = (n_matched / (n_matched + n_dir_mismatch)) if (n_matched + n_dir_mismatch) else None
    entry_overlap_rate = (n_matched / entry_total) if entry_total else None

    return {
        "paper_id": paper_doc["paper_id"],
        "pmid": target_pmid,
        "attribution": SIGNOR_ATTRIBUTION,
        "matched": matched,
        "direction_mismatch": direction_mismatch,
        "curated_only_missed": curated_only_missed,
        "entry_only": entry_only,
        "summary": {
            "curated_total": curated_total,
            "entry_total": entry_total,
            "excluded_non_biological_claims": excluded_non_biological,
            "matched": n_matched,
            "direction_mismatch": n_dir_mismatch,
            "curated_only_missed": n_missed,
            "entry_only": n_entry_only,
            "recall": recall,
            "omission_rate": omission_rate,
            "curated_direction_precision": curated_precision,
            "entry_overlap_rate": entry_overlap_rate,
        },
    }


def render_comparison(result: dict[str, Any]) -> str:
    """Render a compact plain-text summary of a SIGNOR answer-key comparison."""
    s = result["summary"]
    recall_str = f"{s['recall']:.4f}" if s["recall"] is not None else "n/a (0 curated rows)"
    omit_str = f"{s['omission_rate']:.4f}" if s["omission_rate"] is not None else "n/a"
    prec_str = f"{s['curated_direction_precision']:.4f}" if s["curated_direction_precision"] is not None else "n/a"
    lines = [
        f"Paper:                 {result['paper_id']} (PMID {result['pmid']})",
        f"Curated SIGNOR rows:   {s['curated_total']}",
        f"Entry biological claims:{s['entry_total']}",
        f"Matched:               {s['matched']}",
        f"Direction mismatch:    {s['direction_mismatch']}",
        f"Curated only (missed): {s['curated_only_missed']}",
        f"Entry only (outside):  {s['entry_only']}",
        f"Recall:                {recall_str}",
        f"Omission rate:         {omit_str}",
        f"Direction precision:   {prec_str}",
        f"Attribution:           {result['attribution']}",
    ]
    return "\n".join(lines)
