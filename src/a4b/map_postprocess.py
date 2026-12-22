"""Layered post-processing for the biological claims map (KAN-237).

Implements three additive, non-destructive projection layers downstream of the
canonical strict `claims_map.json` without modifying stored YAML or canonical
`status = "edge"` rules:

- Axis 1 (L1 — Gene-unified, same context): collapses resolved `gene:<id>`,
  `rna:<id>`, and `protein:<id>` nodes into canonical `gene:<id>` cluster nodes
  while keeping perturbation target modalities distinct and preserving `form`
  qualifiers inside link keys. Partitions claims by `(modality, form_key)` to
  emit `cross_modality_consistent`, `modality_discordant`, and `form_discordant`.
- Axis 2 (L2 / L3 — Cross-context & endpoint-pair bundles): groups strict links
  across contexts/comparisons/forms and perturbation modalities into L2 predicate
  bundles and L3 endpoint-pair summaries with explicit `context_diff` and
  `context_agreement`, plus opt-in strict 1:1 high-confidence Ensembl Compara
  human-ortholog bridging.
- Axis 3 (Conservative free-text reconciliation): deterministic Tier-1 surface
  canonicalization, strict comparator & `<=4`-char blocklists, curated
  `registry/map_aliases.yaml` loader, `measured_outcome`/`pathway_or_process`
  `concept_group` soft links, and ranked `unresolved_term_candidates`.
"""

from __future__ import annotations

import collections
import functools
import gc
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Iterator
import unicodedata
import weakref

from a4b.concepts import _edit_distance_1
from a4b.registry import Registry, find_repo_root
from a4b.schema_v02 import CLAIM_OPTIONAL_ID_KINDS, REGISTRY_TYPE_BY_KIND, fixed_list, safe_yaml_load

_ID_KIND_SET: frozenset[str] = frozenset((*REGISTRY_TYPE_BY_KIND, "gene_set"))
_STRICT_ID_KIND_SET: frozenset[str] = _ID_KIND_SET - frozenset(CLAIM_OPTIONAL_ID_KINDS)
_KNOWN_PARTICIPANT_KINDS: frozenset[str] = frozenset(
    {
        "perturbation",
        "gene",
        "rna",
        "protein",
        "chemical",
        "disease",
        "anatomy",
        "cell_type",
        "phenotype",
        "organism",
        "complex",
        "variant",
        "cell_line",
        "exposure",
        "pathway_or_process",
        "cellular_component",
        "gene_set",
        "measured_outcome",
        "other",
    }
)
_GENE_KINDS: frozenset[str] = frozenset({"gene", "rna", "protein"})
_ALIAS_PREFIXES: tuple[str, ...] = ("UniProt:", "HGNC:", "MGI:", "RGD:", "ZFIN:", "SGD:", "WB:", "FB:")
_FAMILIES: dict[str, str] = {
    "differs_between": "differs between groups",
    "associated_with": "is associated with",
    "effect_on": "has an effect on",
}

BLOCKLIST_TERMS: frozenset[str] = frozenset(
    {
        "control",
        "controls",
        "wt",
        "wild-type",
        "wild type",
        "vehicle",
        "mock",
        "empty vector",
        "scramble",
        "scrambled",
        "non-target",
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
    }
)

SHORT_TOKEN_MAX_LEN = 4

UK_TO_US_WORDS: dict[str, str] = {
    "tumour": "tumor",
    "tumours": "tumors",
    "tumoural": "tumoral",
    "tumourigenesis": "tumorigenesis",
    "ageing": "aging",
    "behaviour": "behavior",
    "behaviours": "behaviors",
    "leukaemia": "leukemia",
    "leukaemias": "leukemias",
    "oestrogen": "estrogen",
    "oestrogens": "estrogens",
    "haemoglobin": "hemoglobin",
    "ischaemia": "ischemia",
    "ischaemic": "ischemic",
    "oedema": "edema",
    "anaemia": "anemia",
    "diarrhoea": "diarrhea",
    "signalling": "signaling",
}

HEAD_NOUN_SINGULARS: dict[str, str] = {
    "levels": "level",
    "counts": "count",
    "rates": "rate",
    "volumes": "volume",
    "weights": "weight",
    "concentrations": "concentration",
    "activities": "activity",
    "scores": "score",
}

_GREEK_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("\u03b1", "alpha"),
    ("\u03b2", "beta"),
    ("\u03b3", "gamma"),
    ("\u03ba", "kappa"),
)

_ID_SUFFIX_RE = re.compile(
    r"^(?:ENS[A-Z]*G[0-9]+|AT[0-9A-Z]+G[0-9]+|Os[0-9]{2}g[0-9]+|ENSRNA[0-9]+|EPlORYSAT[0-9]+|FBgn[0-9]+|"
    r"(?:MONDO|UBERON|PO|WBbt|CL|MP|CHEBI|MeSH|NCBITaxon|OBI|EFO|CHMO|STATO|NCIT|GO|HP|DOID|UniProt):[A-Za-z0-9_.:-]+)$"
)
_COMMON_TAXON_NAMES: dict[str, str] = {
    "NCBITaxon:9606": "Human",
    "NCBITaxon:10090": "Mouse",
    "NCBITaxon:10116": "Rat",
    "NCBITaxon:7955": "Zebrafish",
    "NCBITaxon:7227": "D. melanogaster",
    "NCBITaxon:6239": "C. elegans",
    "NCBITaxon:4932": "S. cerevisiae",
    "NCBITaxon:4896": "S. pombe",
    "NCBITaxon:3702": "A. thaliana",
    "NCBITaxon:562": "E. coli",
}


def _fold_text(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split()).casefold()


def _fold_internal_separators(text: str) -> str:
    """Fold hyphens/dashes/slashes between word chars while preserving negative markers (`CD4-`, `CD4-CD8+`) and genotypes (`-/-`)."""
    return re.sub(
        r"(?<=\w)(?:[-–—](?!(?:[A-Za-z0-9]+[+-])+(?!\w))|/)(?=\w)",
        " ",
        text,
    )


def is_blocklisted_or_short(label: str) -> bool:
    """Return True if `label` is a generic comparator/experimental term or <=4-char ambiguous token."""
    folded = _fold_text(label)
    if not folded:
        return True
    if folded in BLOCKLIST_TERMS:
        return True
    punct_spaced = " ".join(_fold_internal_separators(folded).split())
    if punct_spaced in BLOCKLIST_TERMS:
        return True
    if len(folded) <= SHORT_TOKEN_MAX_LEN:
        return True
    compact = re.sub(r"[^a-z0-9]", "", folded)
    if len(compact) <= SHORT_TOKEN_MAX_LEN and " " not in folded:
        return True
    return False


def canonicalize_surface_label(label: str) -> str:
    """Deterministic Tier-1 surface canonicalization for identifierless free-text cluster keys."""
    folded = _fold_text(label)
    if is_blocklisted_or_short(folded):
        return folded

    # Fold internal separators before Greek expansion so hyphenated tokens like `TNF-α` normalize cleanly.
    text = _fold_internal_separators(folded)
    for greek, ascii_name in _GREEK_REPLACEMENTS:
        text = text.replace(greek, f" {ascii_name} ")
    text = " ".join(text.split())
    if text in BLOCKLIST_TERMS:
        return text

    tokens = text.split()
    tokens = [UK_TO_US_WORDS.get(tok, tok) for tok in tokens]
    if tokens and (len(tokens) >= 2 or len(tokens[0]) > SHORT_TOKEN_MAX_LEN):
        last = tokens[-1]
        if last in HEAD_NOUN_SINGULARS:
            tokens[-1] = HEAD_NOUN_SINGULARS[last]
    out = " ".join(tokens)
    if is_blocklisted_or_short(out):
        return folded
    return out


def validate_map_aliases_doc(doc: Any) -> dict[tuple[str, str], str]:
    """Validate `registry/map_aliases.yaml` strictly against blocklist and short-token rules."""
    if not isinstance(doc, dict) or doc.get("schema_version") != "0.1":
        raise ValueError("registry/map_aliases.yaml must declare schema_version: '0.1'")
    entries = doc.get("aliases")
    if not isinstance(entries, list):
        raise ValueError("registry/map_aliases.yaml 'aliases' must be a list")

    alias_map: dict[tuple[str, str], str] = {}
    canonicals_by_kind: dict[str, set[str]] = collections.defaultdict(set)
    parsed_entries: list[tuple[int, str, str, list[Any]]] = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"map_aliases[{idx}] must be a mapping")
        kind = str(entry.get("kind") or "").strip()
        raw_canon = str(entry.get("canonical") or "").strip()
        syns = entry.get("synonyms")
        if not kind or kind in _STRICT_ID_KIND_SET or kind == "other":
            raise ValueError(f"map_aliases[{idx}] kind {kind!r} must be an identifierless non-other kind")
        if not raw_canon or is_blocklisted_or_short(raw_canon):
            raise ValueError(f"map_aliases[{idx}] canonical {raw_canon!r} violates blocklist or <=4-char rule")
        canon = canonicalize_surface_label(raw_canon)
        if is_blocklisted_or_short(canon):
            raise ValueError(f"map_aliases[{idx}] normalized canonical {canon!r} violates blocklist or <=4-char rule")
        if not isinstance(syns, list) or not syns:
            raise ValueError(f"map_aliases[{idx}] synonyms must be a non-empty list")

        for existing_canon in canonicals_by_kind[kind]:
            if _edit_distance_1(canon, existing_canon):
                raise ValueError(
                    f"map_aliases[{idx}] canonical {canon!r} is edit-distance 1 from {existing_canon!r}"
                )
        canonicals_by_kind[kind].add(canon)
        parsed_entries.append((idx, kind, canon, syns))

    syns_by_kind: dict[str, dict[str, str]] = collections.defaultdict(dict)
    for idx, kind, canon, syns in parsed_entries:
        prev_canon_target = alias_map.get((kind, canon))
        if prev_canon_target is not None and prev_canon_target != canon:
            raise ValueError(f"map_aliases[{idx}] canonical {canon!r} collides with synonym for {prev_canon_target!r}")
        alias_map[(kind, canon)] = canon
        for raw_syn in syns:
            syn_str = str(raw_syn or "").strip()
            if not syn_str or is_blocklisted_or_short(syn_str):
                raise ValueError(f"map_aliases[{idx}] synonym {syn_str!r} violates blocklist or <=4-char rule")
            syn_norm = canonicalize_surface_label(syn_str)
            if is_blocklisted_or_short(syn_norm):
                raise ValueError(f"map_aliases[{idx}] normalized synonym {syn_norm!r} violates blocklist or <=4-char rule")
            if syn_norm in canonicals_by_kind[kind] and syn_norm != canon:
                raise ValueError(
                    f"map_aliases[{idx}] synonym {syn_norm!r} equals canonical of another entry"
                )
            for other_canon in canonicals_by_kind[kind]:
                if other_canon != canon and _edit_distance_1(syn_norm, other_canon):
                    raise ValueError(
                        f"map_aliases[{idx}] synonym {syn_norm!r} is edit-distance 1 from canonical {other_canon!r}"
                    )
            for other_syn, other_canon in syns_by_kind[kind].items():
                if other_canon != canon and _edit_distance_1(syn_norm, other_syn):
                    raise ValueError(
                        f"map_aliases[{idx}] synonym {syn_norm!r} is edit-distance 1 from synonym {other_syn!r}"
                    )
            prev = alias_map.get((kind, syn_norm))
            if prev is not None and prev != canon:
                raise ValueError(f"map_aliases[{idx}] synonym {syn_norm!r} maps to both {prev!r} and {canon!r}")
            alias_map[(kind, syn_norm)] = canon
            syns_by_kind[kind][syn_norm] = canon
    return alias_map


@functools.lru_cache(maxsize=16)
def _load_map_aliases_cached(alias_path_str: str, mtime_ns: int, size: int) -> dict[tuple[str, str], str]:
    doc = safe_yaml_load(Path(alias_path_str).read_text(encoding="utf-8"))
    return validate_map_aliases_doc(doc)


def load_map_aliases(repo_root: Path | None = None) -> dict[tuple[str, str], str]:
    """Load and validate `registry/map_aliases.yaml`, cached by file path and stat metadata."""
    if repo_root is not None and (Path(repo_root) / "registry" / "seed_terms.yaml").is_file():
        root = Path(repo_root).resolve()
    else:
        root = find_repo_root(repo_root)
    alias_path = root / "registry" / "map_aliases.yaml"
    if not alias_path.is_file():
        return {}
    if alias_path.is_symlink():
        raise ValueError(f"{alias_path} must not be a symlink")
    st = alias_path.stat()
    return dict(_load_map_aliases_cached(str(alias_path.resolve()), st.st_mtime_ns, st.st_size))


def _split_node_id(node_id: str) -> tuple[str | None, str, str]:
    """Return `(paper_prefix, raw_kind, raw_key)` for a canonical `claims_map.json` node ID."""
    first, sep, rest = node_id.partition(":")
    if not sep:
        return None, "other", node_id
    if first in _KNOWN_PARTICIPANT_KINDS:
        return None, first, rest
    raw_kind, sep2, raw_key = rest.partition(":")
    if not sep2:
        return first, "other", rest
    return first, raw_kind, raw_key


def _parse_perturbation_key(raw_key: str) -> tuple[str, str, str] | None:
    """Return `(action, target_kind, target_key)` for `perturbation:<action> <target_kind>:<target_key>`."""
    action, sep, target_part = raw_key.partition(" ")
    if not sep or ":" not in target_part:
        return None
    target_kind, target_key = target_part.split(":", 1)
    return action, target_kind, target_key


_ID_ALIAS_CACHE: "weakref.WeakKeyDictionary[Any, dict[str, str | None]]" = weakref.WeakKeyDictionary()


def build_id_aliases(reg: Registry | None, raw_ids: set[str]) -> dict[str, str]:
    """Build exact 1:1 `UniProt:`/`HGNC:`/`MGI:`... -> Ensembl gene ID aliases from `reg` (cached per Registry)."""
    if reg is None or not raw_ids:
        return {}
    candidates = sorted(rid for rid in raw_ids if rid.startswith(_ALIAS_PREFIXES))
    if not candidates:
        return {}

    try:
        cache = _ID_ALIAS_CACHE.get(reg)
        if cache is None:
            cache = {}
            _ID_ALIAS_CACHE[reg] = cache
    except TypeError:
        cache = None

    aliases: dict[str, str] = {}
    db = getattr(reg, "_db", None)
    for rid in candidates:
        if cache is not None and rid in cache:
            cached = cache[rid]
            if cached is not None:
                aliases[rid] = cached
            continue
        resolved: str | None = None
        term = reg.get(rid)
        if term is not None and term.get("id") and term.get("type") == "gene":
            resolved = str(term["id"])
        elif db is not None:
            rows = db.execute(
                "SELECT DISTINCT t.id, t.taxon FROM keys k JOIN terms t ON t.seq = k.seq "
                "WHERE k.key = ? AND t.type = 'gene'",
                (rid.lower(),),
            ).fetchall()
            if len(rows) == 1:
                resolved = str(rows[0][0])
        if cache is not None:
            cache[rid] = resolved
        if resolved is not None:
            aliases[rid] = resolved
    return aliases


def build_one_to_one_human_orthologs(
    reg: Registry | None,
    gene_ids: set[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Return strict unambiguous 1:1 high-confidence human orthologs `{non_human_gene: {human_id, species_taxon}}`."""
    if reg is None:
        return {}
    db = getattr(reg, "_db", None)
    out: dict[str, dict[str, str]] = {}

    if db is not None:
        if gene_ids is not None:
            cand = sorted(gene_ids)
            if not cand:
                return {}
            ph = ",".join("?" for _ in cand)
            rows = db.execute(
                f"SELECT o.gene, o.human_gene, o.file_id, f.taxon "
                f"FROM orthologs o JOIN ortholog_files f ON f.id = o.file_id "
                f"WHERE o.relation_type = 'one2one' AND o.is_high_confidence = 1 AND o.gene IN ({ph})",
                cand,
            ).fetchall()
            if rows:
                human_fids = sorted({(str(r[1]), int(r[2])) for r in rows})
                ambig_human: set[tuple[str, int]] = set()
                for h_gene, fid in human_fids:
                    cnt_h = db.execute(
                        "SELECT COUNT(DISTINCT gene) FROM orthologs "
                        "WHERE human_gene = ? AND file_id = ? AND relation_type = 'one2one' AND is_high_confidence = 1",
                        (h_gene, fid),
                    ).fetchone()[0]
                    if cnt_h != 1:
                        ambig_human.add((h_gene, fid))
                by_gene: dict[str, set[str]] = collections.defaultdict(set)
                for g, h, _, _ in rows:
                    by_gene[str(g)].add(str(h))
                for g, h, fid, taxon in rows:
                    gs, hs = str(g), str(h)
                    if len(by_gene[gs]) == 1 and (hs, int(fid)) not in ambig_human:
                        out[gs] = {"human_id": hs, "taxon": str(taxon or "")}
        else:
            rows = db.execute(
                "SELECT o.gene, o.human_gene, o.file_id, f.taxon "
                "FROM orthologs o JOIN ortholog_files f ON f.id = o.file_id "
                "WHERE o.relation_type = 'one2one' AND o.is_high_confidence = 1"
            ).fetchall()
            by_gene_all: dict[str, set[str]] = collections.defaultdict(set)
            by_species_human: dict[tuple[int, str], set[str]] = collections.defaultdict(set)
            for g, h, fid, _ in rows:
                by_gene_all[str(g)].add(str(h))
                by_species_human[(int(fid), str(h))].add(str(g))
            for g, h, fid, taxon in rows:
                gs, hs = str(g), str(h)
                if len(by_gene_all[gs]) == 1 and len(by_species_human[(int(fid), hs)]) == 1:
                    out[gs] = {"human_id": hs, "taxon": str(taxon or "")}

    for rel in getattr(reg, "relations", ()) or ():
        if rel.get("predicate") == "ortholog_of" and rel.get("cardinality") == "1:1":
            subj = str(rel.get("subject") or "")
            obj = str(rel.get("object") or "")
            if subj and obj and (gene_ids is None or subj in gene_ids):
                term_s = reg.get(subj)
                out.setdefault(subj, {"human_id": obj, "taxon": str((term_s or {}).get("taxon") or "")})
    return out


def _modality_of_strict_node(node_id: str) -> str:
    _, raw_kind, raw_key = _split_node_id(node_id)
    if raw_kind in _GENE_KINDS:
        return raw_kind
    if raw_kind == "perturbation":
        parsed = _parse_perturbation_key(raw_key)
        if parsed and parsed[1] in _GENE_KINDS:
            return f"perturbation:{parsed[1]}"
    return raw_kind


def _extract_end_form(end_obj: dict[str, Any]) -> Any:
    if "form" in end_obj and end_obj["form"] is not None:
        return end_obj["form"]
    ent = end_obj.get("entity")
    if isinstance(ent, dict) and ent.get("form") is not None:
        return ent["form"]
    return None


def _strip_end_form(end_obj: dict[str, Any]) -> dict[str, Any]:
    cleaned = {k: v for k, v in end_obj.items() if k != "form"}
    if isinstance(cleaned.get("entity"), dict):
        cleaned["entity"] = {k: v for k, v in cleaned["entity"].items() if k != "form"}
    return cleaned


def _format_form_compact(form: Any) -> str:
    if not form:
        return ""
    if not isinstance(form, dict):
        return str(form).strip()
    bits: list[str] = []
    mods = form.get("modifications")
    if isinstance(mods, list):
        for m in mods:
            if not isinstance(m, dict):
                continue
            mtype = str(m.get("type") or "").replace("_", " ").strip()
            res = str(m.get("residue") or "").strip()
            pos = m.get("position")
            site = f"{res}{pos}" if res and pos is not None else (res or (str(pos) if pos is not None else ""))
            txt = " ".join(x for x in (mtype, site) if x)
            if txt:
                bits.append(txt)
    iso = str(form.get("isoform") or "").strip()
    if iso:
        bits.append(iso)
    if form.get("relative_to_total"):
        bits.append("relative to total")
    return ", ".join(bits)


def _format_qty_compact(qty: Any) -> str:
    if not isinstance(qty, dict):
        return str(qty).strip() if qty is not None else ""
    if qty.get("label"):
        return str(qty["label"]).strip()
    unit = str(qty.get("unit") or "").strip()
    if qty.get("min") is not None and qty.get("max") is not None:
        return f"{qty['min']}-{qty['max']} {unit}".strip()
    if qty.get("value") is not None and qty.get("value") != "":
        return f"{qty['value']} {unit}".strip()
    return unit


def _format_comparison_compact(comp: Any) -> str:
    if not comp:
        return ""
    if not isinstance(comp, dict):
        return str(comp)
    bits: list[str] = []
    ctype = str(comp.get("type") or "").strip()
    if ctype:
        bits.append(ctype.replace("_", " "))
    if comp.get("dose"):
        d = _format_qty_compact(comp["dose"])
        if d:
            bits.append(d)
    if comp.get("time"):
        t = _format_qty_compact(comp["time"])
        if t:
            bits.append(f"at {t}")
    comparator = comp.get("comparator")
    if isinstance(comparator, dict):
        clbl = str(comparator.get("id") or comparator.get("label") or "").strip()
        if clbl:
            bits.append(f"vs. {clbl}")
    elif comparator:
        bits.append(f"vs. {comparator}")
    return ", ".join(bits)


def _format_conditions_compact(conditions: Any) -> list[str]:
    if not isinstance(conditions, list):
        return []
    out: list[str] = []
    for cond in conditions:
        if isinstance(cond, dict):
            role = str(cond.get("role") or "").replace("_", " ").strip()
            ent = cond.get("entity")
            elbl = str(ent.get("id") or ent.get("label") or "") if isinstance(ent, dict) else str(cond.get("label") or "")
            txt = " ".join(x for x in (role, elbl) if x)
            if txt:
                out.append(txt)
        elif cond:
            out.append(str(cond))
    return sorted(out)


def _parse_link_key_parts(link_key: str) -> tuple[str, list[dict[str, Any]], dict[str, Any], Any, list[Any]]:
    try:
        parsed = json.loads(link_key)
    except (ValueError, TypeError):
        return "", [{}, {}], {}, None, []
    if not isinstance(parsed, list) or len(parsed) < 5:
        return "", [{}, {}], {}, None, []
    family = str(parsed[0] or "")
    raw_ends = parsed[1] if isinstance(parsed[1], list) else []
    end_objs: list[dict[str, Any]] = []
    for raw_end in raw_ends[:2]:
        if isinstance(raw_end, str):
            try:
                obj = json.loads(raw_end)
                end_objs.append(obj if isinstance(obj, dict) else {"node": raw_end})
            except ValueError:
                end_objs.append({"node": raw_end})
        elif isinstance(raw_end, dict):
            end_objs.append(raw_end)
        else:
            end_objs.append({})
    while len(end_objs) < 2:
        end_objs.append({})
    sig = parsed[2]
    if isinstance(sig, str):
        try:
            sig = json.loads(sig)
        except ValueError:
            sig = {}
    if not isinstance(sig, dict):
        sig = {}
    conditions = parsed[4] if isinstance(parsed[4], list) else []
    parsed_conds: list[Any] = []
    for c in conditions:
        if isinstance(c, str):
            try:
                parsed_conds.append(json.loads(c))
            except ValueError:
                parsed_conds.append(c)
        else:
            parsed_conds.append(c)
    return family, end_objs, sig, parsed[3], parsed_conds


def _build_curated_synonym_lookup(reg: Registry | None) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Index curated_synonyms.yaml entries by (registry_type, folded_synonym) -> registry terms."""
    if reg is None or not hasattr(reg, "curated_synonyms"):
        return {}
    raw = reg.curated_synonyms()
    if not raw:
        return {}
    by_type_syn: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
    for tid, entry in raw.items():
        term = reg.get(tid)
        if term is None or term.get("obsolete"):
            continue
        ttype = str(term.get("type") or entry.get("type") or "")
        for syn in entry.get("add_synonyms") or ():
            key = _fold_text(str(syn))
            if key:
                by_type_syn[(ttype, key)].append(term)
    return dict(by_type_syn)


def _resolve_curated_synonym_term(
    raw_kind: str,
    raw_label: str,
    node_taxa: set[str],
    curated_lookup: dict[tuple[str, str], list[dict[str, Any]]],
) -> dict[str, Any] | None:
    """Resolve an identifierless strict-kind label strictly within its kind's registry types and taxon."""
    if not curated_lookup or is_blocklisted_or_short(raw_label):
        return None
    expected_types = REGISTRY_TYPE_BY_KIND.get(raw_kind)
    if not expected_types:
        return None
    key = _fold_text(raw_label)
    if not key:
        return None
    candidates: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for ttype in sorted(expected_types):
        for term in curated_lookup.get((ttype, key), ()):
            tid = str(term.get("id") or "")
            if not tid or tid in seen_ids:
                continue
            if term.get("type") == "gene":
                t_taxon = term.get("taxon")
                if not node_taxa or not t_taxon or node_taxa != {str(t_taxon)}:
                    continue
            seen_ids.add(tid)
            candidates.append(term)
    if len(candidates) != 1:
        return None
    return candidates[0]


def _canonical_node_for_layer(
    node: dict[str, Any],
    *,
    layer: str,
    reg: Registry | None,
    id_aliases: dict[str, str],
    aliases: dict[tuple[str, str], str],
    orthologs: dict[str, dict[str, str]],
    curated_lookup: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
    node_taxa: set[str] | None = None,
) -> dict[str, Any]:
    """Return canonical node descriptor for `layer` (`L1`, `L2`, `L2_ortholog`)."""
    nid = str(node["id"])
    has_reg = bool(node.get("has_registry_id"))
    raw_label = str(node.get("label") or "")
    paper_prefix, raw_kind, raw_key = _split_node_id(nid)

    # 1. Resolved gene / rna / protein direct participants collapse in L1, L2, L2_ortholog
    if has_reg and paper_prefix is None and raw_kind in _GENE_KINDS:
        canon_gene_id = id_aliases.get(raw_key, raw_key)
        species_taxon = None
        if layer == "L2_ortholog" and canon_gene_id in orthologs:
            species_taxon = orthologs[canon_gene_id].get("taxon") or None
            canon_gene_id = orthologs[canon_gene_id]["human_id"]
        term = reg.get(canon_gene_id) if reg is not None else None
        if species_taxon is None and term is not None:
            species_taxon = term.get("taxon")
        canon_label = str(term["name"]) if (term and term.get("name")) else raw_label
        return {
            "canon_id": f"gene:{canon_gene_id}",
            "kind": "gene",
            "kind_label": "gene",
            "key": canon_gene_id,
            "label": canon_label,
            "has_registry_id": True,
            "registry_id": canon_gene_id,
            "modality": raw_kind,
            "species_taxon": species_taxon,
            "surface_key": None,
            "raw_kind": raw_kind,
        }

    # 2. Perturbation nodes: distinct target modality in L1, grouped across modalities in L2/L2_ortholog
    if raw_kind == "perturbation":
        parsed = _parse_perturbation_key(raw_key)
        if parsed and has_reg and paper_prefix is None:
            action, target_kind, target_key = parsed
            if target_kind in _GENE_KINDS:
                canon_target_id = id_aliases.get(target_key, target_key)
                species_taxon = None
                if layer == "L2_ortholog" and canon_target_id in orthologs:
                    species_taxon = orthologs[canon_target_id].get("taxon") or None
                    canon_target_id = orthologs[canon_target_id]["human_id"]
                term = reg.get(canon_target_id) if reg is not None else None
                if species_taxon is None and term is not None:
                    species_taxon = term.get("taxon")
                target_lbl = str(term["name"]) if (term and term.get("name")) else raw_label.replace(f"{action} of ", "", 1)
                if layer == "L1":
                    return {
                        "canon_id": nid,
                        "kind": "drug_or_perturbation",
                        "kind_label": "drug or perturbation",
                        "key": raw_key,
                        "label": raw_label,
                        "has_registry_id": True,
                        "registry_id": canon_target_id,
                        "modality": f"perturbation:{target_kind}",
                        "species_taxon": species_taxon,
                        "surface_key": None,
                        "raw_kind": raw_kind,
                    }
                canon_key = f"{action} gene:{canon_target_id}"
                return {
                    "canon_id": f"perturbation:{canon_key}",
                    "kind": "drug_or_perturbation",
                    "kind_label": "drug or perturbation",
                    "key": canon_key,
                    "label": f"{action} of {target_lbl}",
                    "has_registry_id": True,
                    "registry_id": canon_target_id,
                    "modality": f"perturbation:{target_kind}",
                    "species_taxon": species_taxon,
                    "surface_key": None,
                    "raw_kind": raw_kind,
                }
        if parsed and not has_reg and layer in ("L2", "L2_ortholog"):
            action, target_kind, target_key = parsed
            resolved_term = _resolve_curated_synonym_term(
                target_kind, target_key, node_taxa or set(), curated_lookup or {}
            )
            if resolved_term is not None:
                tid = str(resolved_term["id"])
                if target_kind in _GENE_KINDS:
                    canon_target_id = id_aliases.get(tid, tid)
                    species_taxon = None
                    if layer == "L2_ortholog" and canon_target_id in orthologs:
                        species_taxon = orthologs[canon_target_id].get("taxon") or None
                        canon_target_id = orthologs[canon_target_id]["human_id"]
                    t_full = reg.get(canon_target_id) if reg is not None else resolved_term
                    if species_taxon is None and t_full is not None:
                        species_taxon = t_full.get("taxon")
                    target_lbl = str(t_full["name"]) if (t_full and t_full.get("name")) else str(resolved_term["name"])
                    canon_key = f"{action} gene:{canon_target_id}"
                else:
                    species_taxon = resolved_term.get("taxon")
                    canon_target_id = tid
                    target_lbl = str(resolved_term.get("name") or target_key)
                    canon_key = f"{action} {target_kind}:{canon_target_id}"
                return {
                    "canon_id": f"perturbation:{canon_key}",
                    "kind": "drug_or_perturbation",
                    "kind_label": "drug or perturbation",
                    "key": canon_key,
                    "label": f"{action} of {target_lbl}",
                    "has_registry_id": True,
                    "registry_id": canon_target_id,
                    "modality": f"perturbation:{target_kind}",
                    "species_taxon": species_taxon,
                    "surface_key": None,
                    "raw_kind": raw_kind,
                }
            if (
                paper_prefix is None
                and target_kind not in _STRICT_ID_KIND_SET
                and target_kind != "other"
                and not is_blocklisted_or_short(target_key)
            ):
                surf = _canonicalize_node_key(target_key, target_kind, aliases)
                if surf is not None:
                    folded_surf = canonicalize_surface_label(target_key)
                    alias_mapped = surf != folded_surf
                    canon_key = f"{action} {target_kind}:{surf}"
                    return {
                        "canon_id": f"perturbation:{canon_key}",
                        "kind": "drug_or_perturbation",
                        "kind_label": "drug or perturbation",
                        "key": canon_key,
                        "label": f"{action} of {surf}" if alias_mapped else raw_label,
                        "has_registry_id": False,
                        "registry_id": None,
                        "modality": f"perturbation:{target_kind}",
                        "species_taxon": None,
                        "surface_key": surf,
                        "raw_kind": raw_kind,
                    }

    # 2b. Identifierless strict-kind nodes resolved via curated_synonyms.yaml in L2/L2_ortholog
    if (
        layer in ("L2", "L2_ortholog")
        and not has_reg
        and raw_kind in _STRICT_ID_KIND_SET
    ):
        resolved_term = _resolve_curated_synonym_term(
            raw_kind, raw_label or raw_key, node_taxa or set(), curated_lookup or {}
        )
        if resolved_term is not None:
            tid = str(resolved_term["id"])
            if raw_kind in _GENE_KINDS:
                canon_gene_id = id_aliases.get(tid, tid)
                species_taxon = None
                if layer == "L2_ortholog" and canon_gene_id in orthologs:
                    species_taxon = orthologs[canon_gene_id].get("taxon") or None
                    canon_gene_id = orthologs[canon_gene_id]["human_id"]
                t_full = reg.get(canon_gene_id) if reg is not None else resolved_term
                if species_taxon is None and t_full is not None:
                    species_taxon = t_full.get("taxon")
                canon_label = str(t_full["name"]) if (t_full and t_full.get("name")) else str(resolved_term["name"])
                return {
                    "canon_id": f"gene:{canon_gene_id}",
                    "kind": "gene",
                    "kind_label": "gene",
                    "key": canon_gene_id,
                    "label": canon_label,
                    "has_registry_id": True,
                    "registry_id": canon_gene_id,
                    "modality": raw_kind,
                    "species_taxon": species_taxon,
                    "surface_key": None,
                    "raw_kind": raw_kind,
                }
            return {
                "canon_id": f"{raw_kind}:{tid}",
                "kind": str(node.get("kind") or raw_kind),
                "kind_label": str(node.get("kind_label") or raw_kind.replace("_", " ")),
                "key": tid,
                "label": str(resolved_term.get("name") or raw_label),
                "has_registry_id": True,
                "registry_id": tid,
                "modality": raw_kind,
                "species_taxon": resolved_term.get("taxon"),
                "surface_key": None,
                "raw_kind": raw_kind,
            }

    # 3. Identifierless non-`other`, non-`STRICT_ID_KIND_SET` nodes get Tier-1 + Tier-2 surface normalization in L2+
    if (
        layer in ("L2", "L2_ortholog")
        and not has_reg
        and paper_prefix is None
        and raw_kind != "perturbation"
        and raw_kind not in _STRICT_ID_KIND_SET
        and raw_kind != "other"
    ):
        surf = _canonicalize_node_key(raw_key, raw_kind, aliases)
        if surf is not None and not is_blocklisted_or_short(raw_label):
            folded_surf = canonicalize_surface_label(raw_key)
            alias_mapped = surf != folded_surf
            return {
                "canon_id": f"{raw_kind}:{surf}",
                "kind": str(node.get("kind") or "other"),
                "kind_label": str(node.get("kind_label") or raw_kind.replace("_", " ")),
                "key": surf,
                "label": surf if alias_mapped else raw_label,
                "has_registry_id": False,
                "registry_id": None,
                "modality": raw_kind,
                "species_taxon": None,
                "surface_key": surf,
                "raw_kind": raw_kind,
            }

    # 4. Default: keep strict node identity intact
    reg_id = None
    if has_reg:
        if raw_kind == "perturbation":
            parsed = _parse_perturbation_key(raw_key)
            reg_id = parsed[2] if parsed else None
        else:
            reg_id = str(node.get("key") or "")
    surf_key = None
    if not has_reg and paper_prefix is None and raw_kind in ("measured_outcome", "pathway_or_process"):
        if not is_blocklisted_or_short(raw_label):
            surf_key = _canonicalize_node_key(raw_key, raw_kind, aliases)
    return {
        "canon_id": nid,
        "kind": str(node.get("kind") or "other"),
        "kind_label": str(node.get("kind_label") or raw_kind.replace("_", " ")),
        "key": str(node.get("key") or ""),
        "label": raw_label,
        "has_registry_id": has_reg,
        "registry_id": reg_id,
        "modality": _modality_of_strict_node(nid),
        "species_taxon": None,
        "surface_key": surf_key,
        "raw_kind": raw_kind,
    }


def _canonicalize_node_key(raw_key: str, raw_kind: str, aliases: dict[tuple[str, str], str]) -> str | None:
    if is_blocklisted_or_short(raw_key):
        return None
    if raw_kind == "measured_outcome" and " of " in raw_key:
        head, tail = raw_key.rsplit(" of ", 1)
        if _ID_SUFFIX_RE.fullmatch(tail.strip()):
            canon_head = canonicalize_surface_label(head)
            canon_head = aliases.get((raw_kind, canon_head), canon_head)
            return f"{canon_head} of {tail.strip()}"
    canon = canonicalize_surface_label(raw_key)
    return aliases.get((raw_kind, canon), canon)


def _node_label_priority(node_id: str) -> tuple[int, str]:
    _, raw_kind, _ = _split_node_id(node_id)
    order = {"gene": 0, "protein": 1, "rna": 2}.get(raw_kind, 3)
    return order, node_id


def _classify_modality_and_form(
    claim_records: list[dict[str, Any]],
) -> tuple[bool, bool, bool, dict[str, dict[str, list[str]]], list[str]]:
    """Partition claims by `(modality_pair, form_pair)` and compute agreement/discordance flags."""
    by_mod_form: dict[tuple[tuple[str, str], tuple[str, str]], list[str]] = collections.defaultdict(list)
    by_form: dict[tuple[str, str], dict[tuple[str, str], set[str]]] = collections.defaultdict(
        lambda: collections.defaultdict(set)
    )
    gene_mods: set[str] = set()
    breakdown: dict[str, dict[str, list[str]]] = collections.defaultdict(lambda: collections.defaultdict(list))

    for rec in claim_records:
        mod_pair = rec["modality_pair"]
        form_pair = rec["form_pair"]
        direction = rec["direction"]
        by_mod_form[(mod_pair, form_pair)].append(direction)
        by_form[form_pair][mod_pair].add(direction)
        for m in mod_pair:
            if m in _GENE_KINDS:
                gene_mods.add(m)
            elif m.startswith("perturbation:"):
                inner = m.split(":", 1)[1]
                if inner in _GENE_KINDS:
                    gene_mods.add(inner)
        mod_lbl = " | ".join(mod_pair)
        form_lbl = " | ".join(x for x in form_pair if x) or "total"
        if direction not in breakdown[mod_lbl][form_lbl]:
            breakdown[mod_lbl][form_lbl].append(direction)

    cross_modality_consistent = False
    modality_discordant = False
    for form_pair, mod_map in by_form.items():
        if len(mod_map) < 2:
            continue
        all_dirs = {d for dirs in mod_map.values() for d in dirs}
        if len(all_dirs) == 1:
            cross_modality_consistent = True
        else:
            modality_discordant = True

    form_discordant = False
    if len(by_form) >= 2:
        dirs_per_form = [frozenset(d for dirs in mod_map.values() for d in dirs) for mod_map in by_form.values()]
        all_form_dirs = {d for fs in dirs_per_form for d in fs}
        if len(all_form_dirs) > 1:
            form_discordant = True

    if modality_discordant:
        cross_modality_consistent = False

    sorted_breakdown = {
        m: {f: sorted(ds) for f, ds in sorted(fm.items())}
        for m, fm in sorted(breakdown.items())
    }
    return (
        cross_modality_consistent,
        modality_discordant,
        form_discordant,
        sorted_breakdown,
        sorted(gene_mods),
    )


def _compute_context_agreement(directions: list[str]) -> str:
    dirs = set(directions)
    if len(dirs) <= 1:
        return "consistent_across_contexts"
    non_null = dirs - {"null", "absent", "not_stated"}
    if len(non_null) >= 2:
        return "context_divergent"
    if len(non_null) == 1 and (dirs & {"null", "absent"}):
        return "mixed_with_null"
    if "null" in dirs or "absent" in dirs:
        return "mixed_with_null"
    return "context_divergent"


def _build_context_diff(
    member_entries: list[dict[str, Any]],
    *,
    labels_by_id: dict[str, str],
) -> dict[str, Any]:
    """Build explicit `shared` vs `differing` context matrix across member strict links (quote-free)."""
    def _lbl(val: str) -> str:
        if val in _COMMON_TAXON_NAMES:
            return _COMMON_TAXON_NAMES[val]
        return labels_by_id.get(val, val)

    row_records: list[dict[str, Any]] = []
    field_keys = (
        "taxon",
        "host_taxon",
        "disease",
        "anatomy",
        "cell_type",
        "cell_line",
        "model",
        "delivery",
        "comparison",
        "conditions",
        "modality",
        "form",
    )

    for entry in member_entries:
        lk = entry["link"]
        ctx = lk.get("context") if isinstance(lk.get("context"), dict) else {}
        key_parts = entry.get("key_parts") or _parse_link_key_parts(str(lk["key"]))
        _, end_objs, _, comp, conds = key_parts
        form_bits = [
            _format_form_compact(_extract_end_form(eobj))
            for eobj in end_objs
            if _extract_end_form(eobj)
        ]
        form_txt = "; ".join(x for x in form_bits if x) or "total"
        mod_txt = " \u2192 ".join(entry["modality_pair"]) if lk.get("directed") else " \u2194 ".join(entry["modality_pair"])
        sigs = sorted(
            {
                str(cl.get("significance_label") or cl.get("significance") or "")
                for p in (lk.get("papers") or [])
                for cl in (p.get("claims") or [])
                if cl.get("significance_label") or cl.get("significance")
            }
        )
        delivery_raw = ctx.get("delivery")
        delivery_val = ""
        if isinstance(delivery_raw, list) and any(x for x in delivery_raw):
            mode = str(delivery_raw[0] or "")
            sites = [_lbl(str(x)) for x in (delivery_raw[1] or []) if x]
            delivery_val = ", ".join(x for x in (mode, *sites) if x)
        model_raw = ctx.get("model")
        model_val = ""
        if isinstance(model_raw, list) and model_raw:
            model_val = ", ".join(
                " ".join(str(part) for part in item if part) if isinstance(item, (list, tuple)) else str(item)
                for item in model_raw
            )

        fields: dict[str, Any] = {
            "taxon": _lbl(str(ctx["taxon"])) if ctx.get("taxon") else "",
            "host_taxon": _lbl(str(ctx["host_taxon"])) if ctx.get("host_taxon") else "",
            "disease": [_lbl(str(x)) for x in (ctx.get("disease") or []) if x],
            "anatomy": [_lbl(str(x)) for x in (ctx.get("anatomy") or []) if x],
            "cell_type": [_lbl(str(x)) for x in (ctx.get("cell_type") or []) if x],
            "cell_line": _lbl(str(ctx["cell_line"])) if ctx.get("cell_line") else "",
            "model": model_val,
            "delivery": delivery_val,
            "comparison": _format_comparison_compact(comp),
            "conditions": _format_conditions_compact(conds),
            "modality": mod_txt,
            "form": form_txt,
        }
        row_records.append(
            {
                "link_key": str(lk["key"]),
                "paper_ids": [str(p["paper_id"]) for p in (lk.get("papers") or []) if p.get("paper_id")],
                "predicate_family": str(lk.get("predicate_family_label") or lk.get("predicate_family") or ""),
                "directions": list(lk.get("directions") or []),
                "significance": sigs,
                "status": str(lk.get("status") or "claim"),
                "species": sorted(x for x in entry["species_set"] if x),
                "fields": fields,
            }
        )

    shared: dict[str, Any] = {}
    differing_fields: list[str] = []
    if len(row_records) == 1:
        f0 = row_records[0]["fields"]
        for fk in field_keys:
            v0 = f0[fk]
            if v0 not in ("", [], None):
                shared[fk] = v0
        rec0 = row_records[0]
        return {
            "shared": shared,
            "differing_fields": differing_fields,
            "rows": [
                {
                    "paper_ids": rec0["paper_ids"],
                    "predicate_family": rec0["predicate_family"],
                    "modality": f0["modality"],
                    "form": f0["form"],
                    "directions": rec0["directions"],
                    "significance": rec0["significance"],
                    "status": rec0["status"],
                    "species": rec0["species"],
                    "differing": {},
                }
            ],
        }
    if row_records:
        for fk in field_keys:
            v0 = row_records[0]["fields"][fk]
            if all(r["fields"][fk] == v0 for r in row_records[1:]):
                if v0 not in ("", [], None):
                    shared[fk] = v0
            else:
                differing_fields.append(fk)

    compact_rows = []
    diff_set = set(differing_fields)
    for rec in row_records:
        diff_only = {
            fk: val
            for fk, val in rec["fields"].items()
            if fk in diff_set and val not in ("", [], None)
        }
        compact_rows.append(
            {
                "paper_ids": rec["paper_ids"],
                "predicate_family": rec["predicate_family"],
                "modality": rec["fields"]["modality"],
                "form": rec["fields"]["form"],
                "directions": rec["directions"],
                "significance": rec["significance"],
                "status": rec["status"],
                "species": rec["species"],
                "differing": diff_only,
            }
        )

    return {
        "shared": shared,
        "differing_fields": differing_fields,
        "rows": compact_rows,
    }


def _collect_node_taxa(cm: dict[str, Any]) -> dict[str, set[str]]:
    """Collect non-host link context taxa keyed by strict node ID."""
    node_taxa: dict[str, set[str]] = collections.defaultdict(set)
    for lk in cm.get("links") or ():
        ctx = lk.get("context") if isinstance(lk.get("context"), dict) else {}
        if ctx.get("taxon") and not ctx.get("host_taxon"):
            tx = str(ctx["taxon"])
            node_taxa[str(lk["source"])].add(tx)
            node_taxa[str(lk["target"])].add(tx)
    return node_taxa


def _collect_unresolved_candidates(
    cm: dict[str, Any],
    *,
    aliases: dict[tuple[str, str], str] | None = None,
    curated_lookup: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
    node_taxa: dict[str, set[str]] | None = None,
    v02_entries: list[dict[str, Any]] | None = None,
    papers_root: Path | None = None,
    allowed_paper_ids: set[str] | None = None,
    excluded_folders: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Rank recurring unresolved ID_KINDS, identifierless concepts, and UNRESOLVED assays."""
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    alias_table = aliases or {}
    taxa_by_node = node_taxa if node_taxa is not None else _collect_node_taxa(cm)

    def _add(kind: str, canon_lbl: str, sample_lbl: str, paper_ids: set[str], occ_count: int, action: str) -> None:
        if not canon_lbl:
            return
        k = (kind, canon_lbl)
        b = buckets.get(k)
        if b is None:
            buckets[k] = {
                "kind": kind,
                "canonical_label": canon_lbl,
                "sample_label": sample_lbl,
                "papers": set(paper_ids),
                "occurrence_count": occ_count,
                "suggested_action": action,
            }
        else:
            b["papers"].update(paper_ids)
            b["occurrence_count"] += occ_count
            if sample_lbl < b["sample_label"]:
                b["sample_label"] = sample_lbl

    node_papers: dict[str, set[str]] = collections.defaultdict(set)
    for lk in cm.get("links") or ():
        pids = {str(p["paper_id"]) for p in (lk.get("papers") or ()) if p.get("paper_id")}
        node_papers[str(lk["source"])].update(pids)
        node_papers[str(lk["target"])].update(pids)

    for node in cm.get("nodes") or ():
        if node.get("has_registry_id"):
            continue
        nid = str(node["id"])
        paper_prefix, raw_kind, raw_key = _split_node_id(nid)
        if raw_kind == "perturbation":
            parsed = _parse_perturbation_key(raw_key)
            if not parsed:
                continue
            _, inner_kind, inner_key = parsed
            if (
                curated_lookup
                and _resolve_curated_synonym_term(inner_kind, inner_key, taxa_by_node.get(nid, set()), curated_lookup)
                is not None
            ):
                continue
            raw_kind = inner_kind
            sample_lbl = inner_key
        else:
            sample_lbl = str(node.get("label") or raw_key)
            if (
                curated_lookup
                and raw_kind in _STRICT_ID_KIND_SET
                and _resolve_curated_synonym_term(raw_kind, sample_lbl, taxa_by_node.get(nid, set()), curated_lookup)
                is not None
            ):
                continue

        if is_blocklisted_or_short(sample_lbl):
            canon_lbl = _fold_text(sample_lbl)
            action = "comparator_or_short_token_review" if canon_lbl in BLOCKLIST_TERMS else "disambiguation_review"
        else:
            canon_lbl = (
                _canonicalize_node_key(sample_lbl, raw_kind, alias_table)
                if raw_kind not in _STRICT_ID_KIND_SET and raw_kind != "other"
                else canonicalize_surface_label(sample_lbl)
            ) or canonicalize_surface_label(sample_lbl)
            if raw_kind in _STRICT_ID_KIND_SET:
                action = "registry_term_lookup"
            elif raw_kind in ("measured_outcome", "pathway_or_process", "cellular_component"):
                action = "seed_term_or_alias_review"
            else:
                action = "free_text_curation_review"

        pids = set(node_papers.get(nid, set()))
        if paper_prefix and not pids:
            pids.add(paper_prefix)
        occ = max(int(node.get("n_claims") or 0), len(pids), 1)
        _add(raw_kind, canon_lbl, sample_lbl, pids, occ, action)

    def _is_open_access_reuse(paper_doc: Any) -> bool:
        return isinstance(paper_doc, dict) and str(paper_doc.get("access_status") or "") == "open_access_reuse"

    if v02_entries is not None:
        for entry in v02_entries:
            pid = str(entry.get("paper_id") or "")
            if allowed_paper_ids is not None and pid not in allowed_paper_ids:
                continue
            if not _is_open_access_reuse(entry.get("paper")):
                continue
            for exp in entry.get("experiments") or ():
                if not isinstance(exp, dict):
                    continue
                assay = str(exp.get("assay") or "")
                if assay.startswith("UNRESOLVED:"):
                    raw_assay = assay[len("UNRESOLVED:") :].strip()
                    if raw_assay:
                        assay_canon = _canonicalize_node_key(raw_assay, "assay", alias_table) or _fold_text(raw_assay)
                        _add(
                            "assay",
                            assay_canon,
                            raw_assay,
                            {pid} if pid else set(),
                            1,
                            "assay_synonym_review",
                        )
    elif papers_root is not None and papers_root.is_dir():
        for exp_yaml in sorted(papers_root.rglob("experiments.yaml")):
            if exp_yaml.is_symlink() or not exp_yaml.is_file():
                continue
            if excluded_folders and exp_yaml.parent.name in excluded_folders:
                continue
            paper_yaml = exp_yaml.parent / "paper.yaml"
            if paper_yaml.is_symlink() or not paper_yaml.is_file():
                continue
            p_doc = safe_yaml_load(paper_yaml.read_text(encoding="utf-8"))
            if not _is_open_access_reuse(p_doc):
                continue
            doc = safe_yaml_load(exp_yaml.read_text(encoding="utf-8"))
            if not isinstance(doc, dict):
                continue
            pid = str(doc.get("paper_id") or "")
            if allowed_paper_ids is not None and pid not in allowed_paper_ids:
                continue
            for exp in doc.get("experiments") or ():
                if not isinstance(exp, dict):
                    continue
                assay = str(exp.get("assay") or "")
                if assay.startswith("UNRESOLVED:"):
                    raw_assay = assay[len("UNRESOLVED:") :].strip()
                    if raw_assay:
                        assay_canon = _canonicalize_node_key(raw_assay, "assay", alias_table) or _fold_text(raw_assay)
                        _add(
                            "assay",
                            assay_canon,
                            raw_assay,
                            {pid} if pid else set(),
                            1,
                            "assay_synonym_review",
                        )

    ranked = [
        {
            "kind": b["kind"],
            "canonical_label": b["canonical_label"],
            "sample_label": b["sample_label"],
            "paper_count": len(b["papers"]),
            "occurrence_count": int(b["occurrence_count"]),
            "suggested_action": b["suggested_action"],
        }
        for b in buckets.values()
    ]
    ranked.sort(key=lambda r: (-r["paper_count"], -r["occurrence_count"], r["kind"], r["canonical_label"]))
    return ranked


def collect_unresolved_terms(
    entries: list[dict[str, Any]],
    *,
    aliases: dict[tuple[str, str], str] | None = None,
    reg: Registry | None = None,
    include_non_reuse: bool = False,
) -> list[dict[str, Any]]:
    """Collect unresolved labels and UNRESOLVED assays across entry dicts, grouping near-duplicates.

    When ``reg`` is supplied, strict-kind labels that resolve deterministically via
    ``curated_synonyms.yaml`` within their kind and taxon are excluded.
    """
    from a4b.schema_v02 import (
        MIGRATION_MARKER,
        _iter_claim_entities,
        _iter_experiment_entities,
        is_method_performance_claim,
    )

    alias_table = aliases or {}
    curated_lookup = _build_curated_synonym_lookup(reg)
    buckets: dict[tuple[str, str], dict[str, Any]] = {}

    def _is_unresolved_entity(ent: dict[str, Any]) -> bool:
        if ent.get("kind") == "method":
            return False
        tid = ent.get("id")
        if isinstance(tid, str) and tid.strip() and not tid.startswith(("UNRESOLVED:", "PENDING:")):
            return False
        return tid != MIGRATION_MARKER

    def _record(kind: str, raw_text: str, paper_id: str, taxon: str | None = None) -> None:
        raw_clean = raw_text.strip()
        if not raw_clean:
            return
        if curated_lookup and kind in _STRICT_ID_KIND_SET:
            node_taxa = {str(taxon)} if taxon else set()
            if _resolve_curated_synonym_term(kind, raw_clean, node_taxa, curated_lookup) is not None:
                return
        if is_blocklisted_or_short(raw_clean):
            canon = _fold_text(raw_clean)
            aliased = False
        elif kind not in _STRICT_ID_KIND_SET and kind != "other":
            base_input = raw_clean
            if kind == "measured_outcome" and " of " in raw_clean:
                head, tail = raw_clean.rsplit(" of ", 1)
                if _ID_SUFFIX_RE.fullmatch(tail.strip()):
                    base_input = head
            base = canonicalize_surface_label(base_input)
            canon = _canonicalize_node_key(raw_clean, kind, alias_table) or canonicalize_surface_label(raw_clean)
            aliased = (kind, base) in alias_table
        else:
            canon = canonicalize_surface_label(raw_clean)
            aliased = False
        b = buckets.setdefault(
            (kind, canon),
            {
                "kind": kind,
                "canonical_label": canon,
                "surface_variants": set(),
                "papers": set(),
                "occurrence_count": 0,
                "resolved_by_alias": aliased,
            },
        )
        b["surface_variants"].add(raw_clean)
        if paper_id:
            b["papers"].add(paper_id)
        b["occurrence_count"] += 1
        b["resolved_by_alias"] = b["resolved_by_alias"] or aliased

    def _entity_taxon(ent: dict[str, Any], default_taxon: str | None) -> str | None:
        raw = ent.get("taxon")
        if isinstance(raw, str) and raw.strip() and raw != MIGRATION_MARKER:
            return raw.strip()
        return default_taxon

    for entry in entries:
        paper_doc = entry.get("paper") if isinstance(entry.get("paper"), dict) else {}
        if not include_non_reuse and str(paper_doc.get("access_status") or "") != "open_access_reuse":
            continue
        pid = str(paper_doc.get("paper_id") or "")
        exp_doc = entry.get("experiments") if isinstance(entry.get("experiments"), dict) else {}
        models = {
            m["model_id"]: m
            for m in (exp_doc.get("models") or ())
            if isinstance(m, dict) and m.get("model_id")
        }
        contexts = {
            c["context_id"]: c
            for c in (exp_doc.get("contexts") or ())
            if isinstance(c, dict) and c.get("context_id")
        }
        for exp in exp_doc.get("experiments") or ():
            assay = str(exp.get("assay") or "")
            if assay.startswith("UNRESOLVED:"):
                _record("assay", assay[len("UNRESOLVED:") :], pid)
        for _, ent, default_taxon in _iter_experiment_entities(exp_doc):
            if _is_unresolved_entity(ent):
                lbl = ent.get("label") or ent.get("defined_as") or ent.get("description") or ent.get("id") or ""
                if isinstance(lbl, str):
                    _record(str(ent.get("kind") or ""), lbl, pid, taxon=_entity_taxon(ent, default_taxon))
        claims_doc = entry.get("claims") if isinstance(entry.get("claims"), dict) else {}
        for idx, claim in enumerate(claims_doc.get("claims") or ()):
            default_taxon = None
            ctx = contexts.get(claim.get("context_id", ""))
            if ctx is not None and not ctx.get("host_taxon"):
                default_taxon = ctx.get("taxon")
                if default_taxon is None and ctx.get("model_id") in models:
                    default_taxon = models[ctx["model_id"]].get("taxon")
            if is_method_performance_claim(claim):
                assay_ref = str((claim.get("task") or {}).get("assay_ref") or "")
                if assay_ref.startswith("UNRESOLVED:"):
                    _record("assay", assay_ref[len("UNRESOLVED:") :], pid)
            for _, ent in _iter_claim_entities(claim, idx):
                if _is_unresolved_entity(ent):
                    lbl = ent.get("label") or ent.get("defined_as") or ent.get("description") or ent.get("id") or ""
                    if isinstance(lbl, str):
                        _record(str(ent.get("kind") or ""), lbl, pid, taxon=_entity_taxon(ent, default_taxon))

    rows = [
        {
            "kind": b["kind"],
            "canonical_label": b["canonical_label"],
            "surface_variants": sorted(b["surface_variants"]),
            "paper_ids": sorted(b["papers"]),
            "paper_count": len(b["papers"]),
            "occurrence_count": int(b["occurrence_count"]),
            "resolved_by_alias": bool(b["resolved_by_alias"]),
        }
        for b in buckets.values()
    ]
    rows.sort(key=lambda r: (-r["paper_count"], -r["occurrence_count"], r["kind"], r["canonical_label"]))
    return rows


def _bundle_hash_id(layer: str, key_str: str) -> str:
    digest = hashlib.sha256(key_str.encode("utf-8")).hexdigest()[:24]
    return f"{layer}:{digest}"


def _build_layer_projection(
    cm: dict[str, Any],
    *,
    layer: str,
    reg: Registry | None,
    id_aliases: dict[str, str],
    aliases: dict[tuple[str, str], str],
    orthologs: dict[str, dict[str, str]],
    association_preds: set[str],
    labels_by_id: dict[str, str],
    curated_lookup: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
    node_taxa: dict[str, set[str]] | None = None,
    parsed_link_keys: dict[str, tuple[str, list[dict[str, Any]], dict[str, Any], Any, list[Any]]] | None = None,
    sql_only: bool = False,
    compact_for_l3: bool = False,
) -> dict[str, Any]:
    """Project `cm` into `L1`, `L2`, or `L2_ortholog` clusters, links, and bundles."""
    raw_nodes = cm.get("nodes") or []
    raw_links = cm.get("links") or []

    if node_taxa is None:
        node_taxa = _collect_node_taxa(cm)

    node_desc_by_strict: dict[str, dict[str, Any]] = {}
    cluster_members: dict[str, dict[str, Any]] = {}

    for node in raw_nodes:
        nid = str(node["id"])
        desc = _canonical_node_for_layer(
            node,
            layer=layer,
            reg=reg,
            id_aliases=id_aliases,
            aliases=aliases,
            orthologs=orthologs,
            curated_lookup=curated_lookup,
            node_taxa=node_taxa.get(nid),
        )
        node_desc_by_strict[nid] = desc
        cid = desc["canon_id"]
        cmem = cluster_members.get(cid)
        if cmem is None:
            cmem = {
                "canon_id": cid,
                "kind": desc["kind"],
                "kind_label": desc["kind_label"],
                "key": desc["key"],
                "label": desc["label"],
                "has_registry_id": desc["has_registry_id"],
                "registry_id": desc["registry_id"],
                "members": [],
                "modalities": set(),
                "species_taxa": set(),
                "papers": set(),
            }
            if not sql_only:
                cmem["claims"] = set()
            cluster_members[cid] = cmem
        cmem["members"].append((nid, desc["modality"], str(node.get("label") or "")))
        if desc["modality"] in _GENE_KINDS:
            cmem["modalities"].add(desc["modality"])
        elif desc["modality"].startswith("perturbation:"):
            cmem["modalities"].add(desc["modality"].split(":", 1)[1])
        if desc["species_taxon"]:
            cmem["species_taxa"].add(desc["species_taxon"])

    # Pick canonical label deterministically: joined identifierless nodes use their canonical key;
    # otherwise prefer gene symbol over protein/rna synonym if reg wasn't loaded.
    for cmem in cluster_members.values():
        if not cmem["has_registry_id"] and len(cmem["members"]) > 1:
            if cmem.get("key") and cmem.get("kind") != "drug_or_perturbation":
                cmem["label"] = cmem["key"]
        elif reg is None and len(cmem["members"]) > 1:
            best_nid, _, best_lbl = min(cmem["members"], key=lambda m: _node_label_priority(m[0]))
            if best_lbl:
                cmem["label"] = best_lbl

    if not sql_only:
        # Track node claim/paper counts from member links & claims (exact count conservation)
        for node in raw_nodes:
            nid = str(node["id"])
            cid = node_desc_by_strict[nid]["canon_id"]
            cmem = cluster_members[cid]
            # Store strict node counts fallback if a node had 0 links (shouldn't happen)
            cmem.setdefault("strict_claims", 0)
            cmem["strict_claims"] += int(node.get("n_claims") or 0)

    bundle_entries: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    noform_first: dict[str, str] = {}
    noform_multi: dict[str, set[str]] = {}

    for lk in raw_links:
        src_strict = str(lk["source"])
        tgt_strict = str(lk["target"])
        src_desc = node_desc_by_strict[src_strict]
        tgt_desc = node_desc_by_strict[tgt_strict]
        src_canon = src_desc["canon_id"]
        tgt_canon = tgt_desc["canon_id"]

        raw_lk_key = str(lk["key"])
        key_parts = (
            parsed_link_keys[raw_lk_key]
            if parsed_link_keys is not None and raw_lk_key in parsed_link_keys
            else _parse_link_key_parts(raw_lk_key)
        )
        family, end_objs, sig, comp, conds = key_parts
        if not family:
            family = str(lk.get("predicate_family") or "")

        mod_src = _modality_of_strict_node(src_strict)
        mod_tgt = _modality_of_strict_node(tgt_strict)
        form_src_obj = _extract_end_form(end_objs[0])
        form_tgt_obj = _extract_end_form(end_objs[1])
        form_src = json.dumps(form_src_obj, sort_keys=True) if form_src_obj is not None else ""
        form_tgt = json.dumps(form_tgt_obj, sort_keys=True) if form_tgt_obj is not None else ""

        end_pair_0 = {**end_objs[0], "node": src_canon}
        end_pair_1 = {**end_objs[1], "node": tgt_canon}

        if family in association_preds:
            pair = sorted(
                [
                    (src_canon, json.dumps(end_pair_0, sort_keys=True), mod_src, form_src, end_pair_0),
                    (tgt_canon, json.dumps(end_pair_1, sort_keys=True), mod_tgt, form_tgt, end_pair_1),
                ],
                key=lambda x: (x[0], x[1]),
            )
            eff_src, eff_end_0, eff_mod_src, eff_form_src, eff_dict_0 = pair[0]
            eff_tgt, eff_end_1, eff_mod_tgt, eff_form_tgt, eff_dict_1 = pair[1]
        else:
            eff_src, eff_end_0, eff_mod_src, eff_form_src, eff_dict_0 = (
                src_canon,
                json.dumps(end_pair_0, sort_keys=True),
                mod_src,
                form_src,
                end_pair_0,
            )
            eff_tgt, eff_end_1, eff_mod_tgt, eff_form_tgt, eff_dict_1 = (
                tgt_canon,
                json.dumps(end_pair_1, sort_keys=True),
                mod_tgt,
                form_tgt,
                end_pair_1,
            )

        if layer == "L1":
            b_key = json.dumps(
                [family, [eff_end_0, eff_end_1], sig, comp, conds],
                sort_keys=True,
            )
            has_form_0 = "form" in eff_dict_0 or (
                isinstance(eff_dict_0.get("entity"), dict) and "form" in eff_dict_0["entity"]
            )
            has_form_1 = "form" in eff_dict_1 or (
                isinstance(eff_dict_1.get("entity"), dict) and "form" in eff_dict_1["entity"]
            )
            noform_0 = (
                json.dumps(_strip_end_form(eff_dict_0), sort_keys=True) if has_form_0 else eff_end_0
            )
            noform_1 = (
                json.dumps(_strip_end_form(eff_dict_1), sort_keys=True) if has_form_1 else eff_end_1
            )
            nf_ends = sorted([noform_0, noform_1]) if family in association_preds else [noform_0, noform_1]
            noform_key = json.dumps([family, nf_ends, sig, comp, conds], sort_keys=True)
            prev_bk = noform_first.get(noform_key)
            if prev_bk is None:
                noform_first[noform_key] = b_key
            elif prev_bk != b_key:
                grp = noform_multi.get(noform_key)
                if grp is None:
                    noform_multi[noform_key] = {prev_bk, b_key}
                else:
                    grp.add(b_key)
        else:
            noform_key = ""
            b_key = json.dumps([family, eff_src, eff_tgt], sort_keys=True)

        species_set = {
            sp
            for sp in (src_desc.get("species_taxon"), tgt_desc.get("species_taxon"))
            if sp
        }
        ent_rec: dict[str, Any] = {
            "link": lk,
            "src_canon": eff_src,
            "tgt_canon": eff_tgt,
            "family": family,
            "directed": family not in association_preds,
            "modality_pair": (eff_mod_src, eff_mod_tgt),
            "form_pair": (eff_form_src, eff_form_tgt),
            "species_set": species_set,
        }
        if not sql_only:
            ent_rec["key_parts"] = key_parts
            ent_rec["noform_key"] = noform_key
        bundle_entries[b_key].append(ent_rec)

        # Accumulate cluster paper/claim counts from finding claims (matching claims_map semantics)
        for p in lk.get("papers") or ():
            pid = str(p.get("paper_id") or "")
            for cl in p.get("claims") or ():
                if cl.get("claim_type") == "open_question":
                    continue
                if sql_only:
                    if pid:
                        cluster_members[src_canon]["papers"].add(pid)
                        cluster_members[tgt_canon]["papers"].add(pid)
                else:
                    cid_str = str(cl["claim_id"])
                    for endpoint in (src_canon, tgt_canon):
                        cluster_members[endpoint]["claims"].add(cid_str)
                        if pid:
                            cluster_members[endpoint]["papers"].add(pid)

    del node_desc_by_strict
    noform_first.clear()

    form_discordant_keys: set[str] = set()
    if layer == "L1" and noform_multi:
        for b_keys in noform_multi.values():
            sib_dirs: set[str] = set()
            for bk in b_keys:
                f_dirs: set[str] = set()
                a_dirs: set[str] = set()
                for ent in bundle_entries[bk]:
                    for p in ent["link"].get("papers") or ():
                        for cl in p.get("claims") or ():
                            d = str(cl["direction"])
                            a_dirs.add(d)
                            if cl.get("claim_type") != "open_question":
                                f_dirs.add(d)
                sib_dirs.update(f_dirs or a_dirs)
                if len(sib_dirs) > 1:
                    break
            if len(sib_dirs) > 1:
                form_discordant_keys.update(b_keys)
    noform_multi.clear()

    bundles: list[dict[str, Any]] = []
    bundle_rows_sql: list[Any] = []
    bundle_member_rows_sql: list[tuple[str, str]] = []
    l3_inputs: list[dict[str, Any]] = []

    for b_key in sorted(bundle_entries):
        entries = bundle_entries.pop(b_key)
        e0 = entries[0]
        family = e0["family"]
        src_canon = e0["src_canon"]
        tgt_canon = e0["tgt_canon"]
        directed = e0["directed"]

        claim_records: list[dict[str, Any]] = []
        all_claim_dirs: list[str] = []
        finding_claim_dirs: list[str] = []
        finding_pids: set[str] = set()
        finding_cids: set[str] | None = set() if compact_for_l3 else None
        by_paper: dict[str, dict[str, Any]] | None = None if sql_only else {}
        has_strict_edge = False
        strict_edge_pids: set[str] = set()
        has_diff_datasets = False
        open_q_count = 0
        open_q_papers: set[str] = set()

        for ent in entries:
            lk = ent["link"]
            is_strict_edge = lk.get("status") == "edge"
            if is_strict_edge:
                has_strict_edge = True
            if lk.get("independence_rule") == "different_datasets":
                has_diff_datasets = True
            for p in lk.get("papers") or ():
                pid = str(p["paper_id"])
                if is_strict_edge and any(cl.get("claim_type") != "open_question" for cl in (p.get("claims") or ())):
                    strict_edge_pids.add(pid)
                p_entry: dict[str, Any] | None = None
                if by_paper is not None:
                    p_entry = by_paper.setdefault(
                        pid,
                        {
                            "paper_id": pid,
                            "year": p.get("year"),
                            "dataset_ids": [] if p.get("dataset_ids") is not None else None,
                            "claims": [],
                            "_seen_cids": set(),
                        },
                    )
                    if p.get("dataset_ids") is None:
                        p_entry["dataset_ids"] = None
                    elif p_entry["dataset_ids"] is not None:
                        merged_ds = set(p_entry["dataset_ids"]) | set(p.get("dataset_ids") or ())
                        p_entry["dataset_ids"] = sorted(merged_ds)

                for cl in p.get("claims") or ():
                    cid = str(cl["claim_id"])
                    direction = str(cl["direction"])
                    is_oq = cl.get("claim_type") == "open_question"
                    all_claim_dirs.append(direction)
                    if is_oq:
                        open_q_count += 1
                        open_q_papers.add(pid)
                    else:
                        finding_claim_dirs.append(direction)
                        finding_pids.add(pid)
                        if finding_cids is not None:
                            finding_cids.add(cid)
                        claim_records.append(
                            {
                                "claim_id": cid,
                                "direction": direction,
                                "modality_pair": ent["modality_pair"],
                                "form_pair": ent["form_pair"],
                            }
                        )
                    if p_entry is not None and cid not in p_entry["_seen_cids"]:
                        p_entry["_seen_cids"].add(cid)
                        p_entry["claims"].append(cl)

        if not claim_records:
            for ent in entries:
                for p in ent["link"].get("papers") or ():
                    for cl in p.get("claims") or ():
                        claim_records.append(
                            {
                                "claim_id": str(cl["claim_id"]),
                                "direction": str(cl["direction"]),
                                "modality_pair": ent["modality_pair"],
                                "form_pair": ent["form_pair"],
                            }
                        )

        directions = sorted(set(finding_claim_dirs or all_claim_dirs))
        directions_agree = len(directions) == 1
        cross_mod_consistent, mod_discordant, form_discordant, mod_breakdown, gene_mods = (
            _classify_modality_and_form(claim_records)
        )
        if b_key in form_discordant_keys:
            form_discordant = True
        ctx_agreement = _compute_context_agreement(directions)
        context_diff = _build_context_diff(entries, labels_by_id=labels_by_id)
        bundle_status = "gene_unified_same_ctx" if layer == "L1" else "related_across_contexts"
        bundle_id = _bundle_hash_id(layer, b_key)
        n_claims = len(finding_claim_dirs)
        n_papers = len(finding_pids)
        species_all = sorted({sp for ent in entries for sp in ent["species_set"] if sp})
        member_link_keys = [str(ent["link"]["key"]) for ent in entries]

        if sql_only:
            src_cid = f"{layer}:{src_canon}"
            tgt_cid = f"{layer}:{tgt_canon}"
            diff_payload = {
                **context_diff,
                "bundle_status": bundle_status,
                "has_strict_edge": has_strict_edge,
                "strict_edge_papers": len(strict_edge_pids),
                "cross_modality_consistent": cross_mod_consistent,
                "modality_discordant": mod_discordant,
                "form_discordant": form_discordant,
                "modality_breakdown": mod_breakdown,
                "gene_modalities": gene_mods,
                "species": species_all,
                "directions": directions,
                "directions_agree": directions_agree,
            }
            bundle_rows_sql.append(
                (
                    bundle_id,
                    layer,
                    src_cid,
                    tgt_cid,
                    family,
                    1 if directed else 0,
                    n_papers,
                    n_claims,
                    len(entries),
                    ctx_agreement,
                    1 if mod_discordant else 0,
                    json.dumps(diff_payload, ensure_ascii=False, sort_keys=True),
                )
            )
            for lk_key in member_link_keys:
                bundle_member_rows_sql.append((bundle_id, lk_key))
            if compact_for_l3:
                l3_inputs.append(
                    {
                        "source": src_canon,
                        "target": tgt_canon,
                        "paper_ids": finding_pids,
                        "claim_ids": finding_cids or set(),
                        "directions": directions,
                        "predicate_family": family,
                        "member_link_keys": member_link_keys,
                        "modality_discordant": mod_discordant,
                        "form_discordant": form_discordant,
                        "context_diff_rows": context_diff.get("rows") or (),
                    }
                )
            continue

        assert by_paper is not None
        papers_list = []
        for pid in sorted(by_paper):
            pe = by_paper[pid]
            papers_list.append(
                {
                    "paper_id": pe["paper_id"],
                    "year": pe["year"],
                    "dataset_ids": pe["dataset_ids"],
                    "claims": sorted(pe["claims"], key=lambda c: str(c["claim_id"])),
                }
            )

        pred_label = str(
            entries[0]["link"].get("predicate_family_label")
            or _FAMILIES.get(family)
            or family.replace("_", " ")
        )
        first_ctx = entries[0]["link"].get("context") or {}

        bundle_obj = {
            "key": bundle_id,
            "raw_key": b_key,
            "noform_key": entries[0]["noform_key"],
            "source": src_canon,
            "target": tgt_canon,
            "directed": directed,
            "predicate_family": family,
            "predicate_family_label": pred_label,
            "context": first_ctx,
            "n_claims": n_claims,
            "n_papers": n_papers,
            "papers": papers_list,
            "directions": directions,
            "directions_agree": directions_agree,
            "independence_rule": "different_datasets" if has_diff_datasets else "different_paper_ids",
            # Never promote multi-member or cross-context bundles to strict status="edge";
            # preserve status="edge" only for unbundled 1-member passthroughs of an L0 strict edge.
            "status": "edge" if (has_strict_edge and len(entries) == 1) else "claim",
            "bundle_status": bundle_status,
            "has_strict_edge": has_strict_edge,
            "strict_edge_papers": len(strict_edge_pids),
            "strict_link_count": len(entries),
            "member_link_keys": member_link_keys,
            "cross_modality_consistent": cross_mod_consistent,
            "modality_discordant": mod_discordant,
            "form_discordant": form_discordant,
            "modality_breakdown": mod_breakdown,
            "gene_modalities": gene_mods,
            "species": species_all,
            "context_agreement": ctx_agreement,
            "context_diff": context_diff,
        }
        if open_q_count:
            bundle_obj["open_question_count"] = open_q_count
            bundle_obj["open_question_papers"] = len(open_q_papers)

        bundles.append(bundle_obj)

    if not sql_only:
        for b in bundles:
            src_cid = f"{layer}:{b['source']}"
            tgt_cid = f"{layer}:{b['target']}"
            diff_payload = {
                **b["context_diff"],
                "bundle_status": b["bundle_status"],
                "has_strict_edge": b["has_strict_edge"],
                "strict_edge_papers": b["strict_edge_papers"],
                "cross_modality_consistent": b["cross_modality_consistent"],
                "modality_discordant": b["modality_discordant"],
                "form_discordant": b["form_discordant"],
                "modality_breakdown": b["modality_breakdown"],
                "gene_modalities": b["gene_modalities"],
                "species": b["species"],
                "directions": b["directions"],
                "directions_agree": b["directions_agree"],
            }
            bundle_rows_sql.append(
                {
                    "bundle_id": b["key"],
                    "layer": layer,
                    "source_cluster_id": src_cid,
                    "target_cluster_id": tgt_cid,
                    "predicate_family": b["predicate_family"],
                    "directed": 1 if b["directed"] else 0,
                    "paper_count": b["n_papers"],
                    "claim_count": b["n_claims"],
                    "strict_link_count": b["strict_link_count"],
                    "context_agreement": b["context_agreement"],
                    "modality_discordant": 1 if b["modality_discordant"] else 0,
                    "context_diff_json": json.dumps(diff_payload, ensure_ascii=False, sort_keys=True),
                }
            )
            for lk_key in b["member_link_keys"]:
                bundle_member_rows_sql.append((b["key"], lk_key))

    nodes_out: list[dict[str, Any]] = []
    node_cluster_rows: list[Any] = []
    node_member_rows: list[tuple[str, str, str]] = []
    for cid in sorted(cluster_members):
        cmem = cluster_members.pop(cid)
        n_papers = len(cmem["papers"])
        sql_cid = f"{layer}:{cid}"
        if sql_only:
            node_cluster_rows.append(
                (
                    sql_cid,
                    layer,
                    str(cmem["label"]),
                    str(cmem["registry_id"]) if cmem["registry_id"] is not None else None,
                    len(cmem["members"]),
                    n_papers,
                )
            )
        else:
            n_claims = len(cmem["claims"])
            modalities = sorted(cmem["modalities"])
            species = sorted(_COMMON_TAXON_NAMES.get(t, t) for t in cmem["species_taxa"] if t)
            nodes_out.append(
                {
                    "id": cid,
                    "kind": cmem["kind"],
                    "kind_label": cmem["kind_label"],
                    "key": cmem["key"],
                    "label": cmem["label"],
                    "has_registry_id": cmem["has_registry_id"],
                    "n_claims": n_claims,
                    "n_papers": n_papers,
                    "modalities": modalities,
                    "species": species,
                    "member_count": len(cmem["members"]),
                    "member_node_ids": [m[0] for m in sorted(cmem["members"])],
                }
            )
            node_cluster_rows.append(
                {
                    "cluster_id": sql_cid,
                    "layer": layer,
                    "canonical_label": cmem["label"],
                    "registry_id": cmem["registry_id"],
                    "member_count": len(cmem["members"]),
                    "paper_count": n_papers,
                }
            )
        for strict_nid, role, _ in sorted(cmem["members"]):
            node_member_rows.append((sql_cid, str(strict_nid), str(role)))

    if sql_only:
        res: dict[str, Any] = {
            "node_clusters": node_cluster_rows,
            "node_cluster_members": node_member_rows,
            "link_bundles": bundle_rows_sql,
            "link_bundle_members": bundle_member_rows_sql,
        }
        if compact_for_l3:
            res["l3_inputs"] = l3_inputs
        return res

    stats = {
        "node_count": len(nodes_out),
        "link_count": len(bundles),
        "multi_paper_nodes": sum(1 for n in nodes_out if n["n_papers"] >= 2),
        "multi_paper_bundles": sum(1 for b in bundles if b["n_papers"] >= 2),
        "cross_modality_consistent": sum(1 for b in bundles if b["cross_modality_consistent"]),
        "modality_discordant": sum(1 for b in bundles if b["modality_discordant"]),
        "form_discordant": sum(1 for b in bundles if b["form_discordant"]),
        "context_divergent": sum(1 for b in bundles if b["context_agreement"] == "context_divergent"),
        "mixed_with_null": sum(1 for b in bundles if b["context_agreement"] == "mixed_with_null"),
    }

    return {
        "nodes": nodes_out,
        "links": bundles,
        "node_clusters": node_cluster_rows,
        "node_cluster_members": node_member_rows,
        "link_bundles": bundle_rows_sql,
        "link_bundle_members": bundle_member_rows_sql,
        "stats": stats,
    }


def _build_l3_endpoint_bundles(
    l2_layer: dict[str, Any],
    *,
    labels_by_id: dict[str, str],
    sql_only: bool = False,
) -> dict[str, Any]:
    """Build L3 endpoint-pair summaries aggregating all predicate families between two entities."""
    by_pair: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
    items = l2_layer["links"] if "links" in l2_layer else l2_layer["l3_inputs"]
    for b in items:
        s, t = str(b["source"]), str(b["target"])
        pair = (s, t) if s <= t else (t, s)
        by_pair[pair].append(b)

    l3_bundles: list[Any] = []
    l3_members: list[tuple[str, str]] = []
    for pair in sorted(by_pair):
        members = by_pair.pop(pair)
        b_key = json.dumps(["endpoint_pair", pair[0], pair[1]], sort_keys=True)
        bid = _bundle_hash_id("L3", b_key)
        if "paper_ids" in members[0]:
            pids: set[str] = set()
            cids: set[str] = set()
            for m in members:
                pids.update(m["paper_ids"])
                cids.update(m["claim_ids"])
            combined_rows = [row for m in members for row in m["context_diff_rows"]]
        else:
            pids = {
                p["paper_id"]
                for m in members
                for p in m["papers"]
                if any(cl.get("claim_type") != "open_question" for cl in (p.get("claims") or ()))
            }
            cids = {
                cl["claim_id"]
                for m in members
                for p in m["papers"]
                for cl in p["claims"]
                if cl.get("claim_type") != "open_question"
            }
            combined_rows = [row for m in members for row in (m["context_diff"].get("rows") or ())]
        dirs = sorted({d for m in members for d in m["directions"]})
        preds = sorted({m["predicate_family"] for m in members})
        strict_keys = sorted({lk_key for m in members for lk_key in m["member_link_keys"]})
        mod_disc = any(m["modality_discordant"] for m in members)
        form_disc = any(m["form_discordant"] for m in members)
        ctx_ag = _compute_context_agreement(dirs)
        l3_diff = {
            "predicates": preds,
            "rows": combined_rows,
            "source_label": labels_by_id.get(pair[0], pair[0]),
            "target_label": labels_by_id.get(pair[1], pair[1]),
            "form_discordant": form_disc,
            "modality_discordant": mod_disc,
            "directions": dirs,
            "directions_agree": len(dirs) == 1,
        }
        diff_json = json.dumps(l3_diff, ensure_ascii=False, sort_keys=True)
        if sql_only:
            l3_bundles.append(
                (
                    bid,
                    "L3",
                    f"L2:{pair[0]}",
                    f"L2:{pair[1]}",
                    "endpoint_pair",
                    0,
                    len(pids),
                    len(cids),
                    len(strict_keys),
                    ctx_ag,
                    1 if mod_disc else 0,
                    diff_json,
                )
            )
        else:
            l3_bundles.append(
                {
                    "bundle_id": bid,
                    "layer": "L3",
                    "source_cluster_id": f"L2:{pair[0]}",
                    "target_cluster_id": f"L2:{pair[1]}",
                    "predicate_family": "endpoint_pair",
                    "directed": 0,
                    "paper_count": len(pids),
                    "claim_count": len(cids),
                    "strict_link_count": len(strict_keys),
                    "context_agreement": ctx_ag,
                    "modality_discordant": 1 if mod_disc else 0,
                    "context_diff_json": diff_json,
                }
            )
        for lk_key in strict_keys:
            l3_members.append((bid, lk_key))

    return {"link_bundles": l3_bundles, "link_bundle_members": l3_members}


def _build_concept_groups(
    cm: dict[str, Any],
    *,
    aliases: dict[tuple[str, str], str],
    sql_only: bool = False,
) -> dict[str, Any]:
    """Emit cross-kind soft links (`concept_group`) when `measured_outcome` and `pathway_or_process` share text."""
    by_surface: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for node in cm.get("nodes") or ():
        if node.get("has_registry_id"):
            continue
        nid = str(node["id"])
        paper_prefix, raw_kind, raw_key = _split_node_id(nid)
        if paper_prefix is not None or raw_kind not in ("measured_outcome", "pathway_or_process"):
            continue
        label = str(node.get("label") or raw_key)
        if is_blocklisted_or_short(label):
            continue
        surf = _canonicalize_node_key(raw_key, raw_kind, aliases)
        if not surf:
            continue
        by_surface[surf].append(
            {
                "node_id": nid,
                "kind": raw_kind,
                "label": label,
                "n_papers": int(node.get("n_papers") or 0),
                "n_claims": int(node.get("n_claims") or 0),
            }
        )

    groups: list[dict[str, Any]] = []
    node_clusters: list[Any] = []
    node_cluster_members: list[tuple[str, str, str]] = []
    for surf in sorted(by_surface):
        members = by_surface.pop(surf)
        kinds = {m["kind"] for m in members}
        if len(kinds) < 2:
            continue
        cid = f"concept_group:{surf}"
        members_sorted = sorted(members, key=lambda m: (m["kind"], m["node_id"]))
        paper_count = max(m["n_papers"] for m in members_sorted)
        if sql_only:
            node_clusters.append(
                (cid, "concept_group", surf, None, len(members_sorted), paper_count)
            )
        else:
            groups.append(
                {
                    "group_id": cid,
                    "canonical_label": surf,
                    "members": members_sorted,
                }
            )
            node_clusters.append(
                {
                    "cluster_id": cid,
                    "layer": "concept_group",
                    "canonical_label": surf,
                    "registry_id": None,
                    "member_count": len(members_sorted),
                    "paper_count": paper_count,
                }
            )
        for m in members_sorted:
            node_cluster_members.append((cid, m["node_id"], m["kind"]))

    if sql_only:
        return {
            "node_clusters": node_clusters,
            "node_cluster_members": node_cluster_members,
        }
    return {
        "groups": groups,
        "node_clusters": node_clusters,
        "node_cluster_members": node_cluster_members,
    }


def _prepare_postprocess_context(
    cm: dict[str, Any],
    *,
    reg: Registry | None = None,
    repo_root: Path | None = None,
    aliases: dict[tuple[str, str], str] | None = None,
) -> tuple[
    dict[tuple[str, str], str],
    set[str],
    dict[tuple[str, str], list[dict[str, Any]]],
    dict[str, set[str]],
    dict[str, str],
    dict[str, str],
    dict[str, dict[str, str]],
]:
    loaded_aliases = aliases if aliases is not None else load_map_aliases(repo_root)
    association_preds = set(fixed_list("association_predicates", repo_root))

    raw_gene_ids: set[str] = set()
    labels_by_id: dict[str, str] = {}
    curated_lookup = _build_curated_synonym_lookup(reg)
    node_taxa_all = _collect_node_taxa(cm)
    for node in cm.get("nodes") or ():
        nid = str(node["id"])
        lbl = str(node.get("label") or "")
        labels_by_id[nid] = lbl
        if node.get("has_registry_id"):
            if node.get("key"):
                labels_by_id[str(node["key"])] = lbl
            _, raw_kind, raw_key = _split_node_id(nid)
            if raw_kind in _GENE_KINDS:
                raw_gene_ids.add(raw_key)
            elif raw_kind == "perturbation":
                parsed = _parse_perturbation_key(raw_key)
                if parsed and parsed[1] in _GENE_KINDS:
                    raw_gene_ids.add(parsed[2])
        elif curated_lookup:
            _, raw_kind, raw_key = _split_node_id(nid)
            if raw_kind in _STRICT_ID_KIND_SET:
                term = _resolve_curated_synonym_term(raw_kind, lbl or raw_key, node_taxa_all.get(nid, set()), curated_lookup)
                if term is not None:
                    tid = str(term["id"])
                    tname = str(term.get("name") or lbl)
                    if raw_kind in _GENE_KINDS:
                        raw_gene_ids.add(tid)
                        labels_by_id.setdefault(f"gene:{tid}", tname)
                    else:
                        labels_by_id.setdefault(f"{raw_kind}:{tid}", tname)
                    labels_by_id.setdefault(tid, tname)
            elif raw_kind == "perturbation":
                parsed = _parse_perturbation_key(raw_key)
                if parsed:
                    action, target_kind, target_key = parsed
                    term = _resolve_curated_synonym_term(target_kind, target_key, node_taxa_all.get(nid, set()), curated_lookup)
                    if term is not None:
                        tid = str(term["id"])
                        tname = str(term.get("name") or target_key)
                        canon_target_kind = "gene" if target_kind in _GENE_KINDS else target_kind
                        if target_kind in _GENE_KINDS:
                            raw_gene_ids.add(tid)
                        labels_by_id.setdefault(f"perturbation:{action} {canon_target_kind}:{tid}", f"{action} of {tname}")

    id_aliases = build_id_aliases(reg, raw_gene_ids)
    canon_gene_ids = {id_aliases.get(gid, gid) for gid in raw_gene_ids}
    orthologs_1to1 = build_one_to_one_human_orthologs(reg, canon_gene_ids)
    return loaded_aliases, association_preds, curated_lookup, node_taxa_all, labels_by_id, id_aliases, orthologs_1to1


def iter_postprocess_layers(
    cm: dict[str, Any],
    *,
    reg: Registry | None = None,
    repo_root: Path | None = None,
    aliases: dict[tuple[str, str], str] | None = None,
    v02_entries: list[dict[str, Any]] | None = None,
    papers_root: Path | None = None,
    allowed_paper_ids: set[str] | None = None,
    excluded_folders: set[str] | None = None,
    include_unresolved: bool = True,
) -> Iterator[tuple[str, Any]]:
    """Yield SQLite-ready post-processing layers one at a time to bound peak RSS.

    Yield order: optional `unresolved`, `L1`, `L2`, `L3`, `L2_ortholog`, `concept_groups`.
    `unresolved` runs first so callers can release `v02_entries` before the layer projections.
    """
    loaded_aliases, association_preds, curated_lookup, node_taxa_all, labels_by_id, id_aliases, orthologs_1to1 = (
        _prepare_postprocess_context(cm, reg=reg, repo_root=repo_root, aliases=aliases)
    )

    if include_unresolved:
        unresolved = _collect_unresolved_candidates(
            cm,
            aliases=loaded_aliases,
            curated_lookup=curated_lookup,
            node_taxa=node_taxa_all,
            v02_entries=v02_entries,
            papers_root=papers_root,
            allowed_paper_ids=allowed_paper_ids,
            excluded_folders=excluded_folders,
        )
        v02_entries = None
        yield "unresolved", unresolved
        del unresolved
        gc.collect()
    else:
        v02_entries = None

    l1 = _build_layer_projection(
        cm,
        layer="L1",
        reg=reg,
        id_aliases=id_aliases,
        aliases=loaded_aliases,
        orthologs={},
        association_preds=association_preds,
        labels_by_id=labels_by_id,
        curated_lookup=curated_lookup,
        node_taxa=node_taxa_all,
        sql_only=True,
    )
    yield "L1", l1
    del l1
    gc.collect()

    l2 = _build_layer_projection(
        cm,
        layer="L2",
        reg=reg,
        id_aliases=id_aliases,
        aliases=loaded_aliases,
        orthologs={},
        association_preds=association_preds,
        labels_by_id=labels_by_id,
        curated_lookup=curated_lookup,
        node_taxa=node_taxa_all,
        sql_only=True,
        compact_for_l3=True,
    )
    l3_inputs = l2.pop("l3_inputs")
    l3_labels = dict(labels_by_id)
    for nc in l2["node_clusters"]:
        cid_no_prefix = nc[0][3:]
        lbl = nc[2]
        if cid_no_prefix and lbl:
            l3_labels[cid_no_prefix] = lbl
    yield "L2", l2
    del l2
    gc.collect()

    l3 = _build_l3_endpoint_bundles({"l3_inputs": l3_inputs}, labels_by_id=l3_labels, sql_only=True)
    del l3_inputs, l3_labels
    yield "L3", l3
    del l3
    gc.collect()

    l2_orth = _build_layer_projection(
        cm,
        layer="L2_ortholog",
        reg=reg,
        id_aliases=id_aliases,
        aliases=loaded_aliases,
        orthologs=orthologs_1to1,
        association_preds=association_preds,
        labels_by_id=labels_by_id,
        curated_lookup=curated_lookup,
        node_taxa=node_taxa_all,
        sql_only=True,
    )
    yield "L2_ortholog", l2_orth
    del l2_orth, orthologs_1to1, id_aliases, labels_by_id, curated_lookup, node_taxa_all
    gc.collect()

    concept_groups = _build_concept_groups(cm, aliases=loaded_aliases, sql_only=True)
    yield "concept_groups", concept_groups
    del concept_groups


def postprocess_claims_map(
    cm: dict[str, Any],
    *,
    reg: Registry | None = None,
    repo_root: Path | None = None,
    aliases: dict[tuple[str, str], str] | None = None,
    v02_entries: list[dict[str, Any]] | None = None,
    papers_root: Path | None = None,
    allowed_paper_ids: set[str] | None = None,
    excluded_folders: set[str] | None = None,
) -> dict[str, Any]:
    """Build all additive KAN-237 post-processing projections from canonical `claims_map.json`."""
    loaded_aliases, association_preds, curated_lookup, node_taxa_all, labels_by_id, id_aliases, orthologs_1to1 = (
        _prepare_postprocess_context(cm, reg=reg, repo_root=repo_root, aliases=aliases)
    )
    parsed_link_keys = {
        str(lk["key"]): _parse_link_key_parts(str(lk["key"]))
        for lk in (cm.get("links") or ())
    }

    l1 = _build_layer_projection(
        cm,
        layer="L1",
        reg=reg,
        id_aliases=id_aliases,
        aliases=loaded_aliases,
        orthologs={},
        association_preds=association_preds,
        labels_by_id=labels_by_id,
        curated_lookup=curated_lookup,
        node_taxa=node_taxa_all,
        parsed_link_keys=parsed_link_keys,
    )
    l2 = _build_layer_projection(
        cm,
        layer="L2",
        reg=reg,
        id_aliases=id_aliases,
        aliases=loaded_aliases,
        orthologs={},
        association_preds=association_preds,
        labels_by_id=labels_by_id,
        curated_lookup=curated_lookup,
        node_taxa=node_taxa_all,
        parsed_link_keys=parsed_link_keys,
    )
    l2_orth = _build_layer_projection(
        cm,
        layer="L2_ortholog",
        reg=reg,
        id_aliases=id_aliases,
        aliases=loaded_aliases,
        orthologs=orthologs_1to1,
        association_preds=association_preds,
        labels_by_id=labels_by_id,
        curated_lookup=curated_lookup,
        node_taxa=node_taxa_all,
        parsed_link_keys=parsed_link_keys,
    )
    l3_labels = {
        **labels_by_id,
        **{
            str(n["id"]): str(n["label"])
            for n in l2.get("nodes") or ()
            if n.get("id") and n.get("label")
        },
    }
    l3 = _build_l3_endpoint_bundles(l2, labels_by_id=l3_labels)
    concept_groups = _build_concept_groups(cm, aliases=loaded_aliases)
    unresolved = _collect_unresolved_candidates(
        cm,
        aliases=loaded_aliases,
        curated_lookup=curated_lookup,
        node_taxa=node_taxa_all,
        v02_entries=v02_entries,
        papers_root=papers_root,
        allowed_paper_ids=allowed_paper_ids,
        excluded_folders=excluded_folders,
    )

    return {
        "layers": {
            "L1": l1,
            "L2": l2,
            "L2_ortholog": l2_orth,
            "L3": l3,
        },
        "concept_groups": concept_groups,
        "unresolved_candidates": unresolved,
        "id_aliases": id_aliases,
        "orthologs_1to1": orthologs_1to1,
    }
