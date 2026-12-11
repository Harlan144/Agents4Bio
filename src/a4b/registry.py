"""Registry loader, fuzzy lookup, sex-marker defaults, and ortholog/ontology relation helpers.

Terms come from the hand-kept registry/seed_terms.yaml (concepts, signatures, relations, sex markers, priors)
and the generated v1 files, built by scripts/build_registry_v1.py and listed in registry_v1_sources.yaml: the
snapshot registry_v1_terms.jsonl.gz (core ontologies and the genes of the core species), a gene file and an
ortholog file per further species under species/, registry_v1_species_taxa.jsonl.gz (the organisms of the listed
species and their aliases, which resolve without the taxonomy), and optionally registry_v1_taxonomy.jsonl.gz (NCBI
Taxonomy, kept outside the repository and loaded when present in data_dir or via taxonomy_dir / A4B_TAXONOMY_DIR).
They are read from registry/ or from the folder passed as data_dir. On first load they are indexed into
<data_dir>/build/registry_v1.sqlite (or A4B_REGISTRY_INDEX when set), and rebuilt whenever the sha256 of any of them changes. A seed term wins
over a v1 term with the same ID. The v1 synonyms are added to it only when the two names agree; where they differ
(registry/registry_v1_seed_check.tsv) the seed record is used alone and the v1 entry is not searched.
Taxa are kept apart from the other terms: they resolve by ID (get, exists, terms[...]) and by name
(lookup_taxon), but are not part of lookup, len(terms) or iteration over terms.

lookup and lookup_taxon return a list that also carries the notices the registry printed to stderr (.notices);
taxon_note(id) gives the reason an organism ID does not resolve, or the message of an alias.
"""

from __future__ import annotations

import collections
from collections.abc import Iterable, Iterator, Mapping
import copy
import functools
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
from a4b._common import (
    CHEBI_ID_RE,
    CHEMBL_ID_RE,
    load_chembl_to_chebi_crosswalk,
    normalise_chebi_id,
    normalise_chembl_id,
)
from a4b._sqlite import sqlite3
import re
import stat
import sys
import tempfile
from typing import Any
import yaml

V1_SNAPSHOT = "registry_v1_terms.jsonl.gz"
V1_MANIFEST = "registry_v1_sources.yaml"
MONDO_EXACT_SYNONYMS = "mondo_exact_synonyms.tsv.gz"
MONDO_EXACT_SYNONYMS_SHA256 = "936d43ef43930c15afc55c60b14fbdd1c01983fc528bc41902ceb0f681211302"
CURATED_SYNONYMS = "curated_synonyms.yaml"
CURATED_SYNONYMS_SCHEMA_VERSION = "0.1"
V1_INDEX = Path("build") / "registry_v1.sqlite"
V1_INDEX_WITH_TAXONOMY = Path("build") / "registry_v1_with_taxonomy.sqlite"
INDEX_ENV = "A4B_REGISTRY_INDEX"
TAXONOMY_DIR_ENV = "A4B_TAXONOMY_DIR"
_SQLITE_SUFFIXES = {".sqlite", ".sqlite3", ".db"}
TAXON_PREFIX = "NCBITaxon:"
INDEX_FORMAT = "7"
PARENT_RELATIONS = frozenset({"is_a", "part_of"})
DEFAULT_ANCESTOR_MAX_DEPTH = 64
TAXON_ID_RE = re.compile(r"NCBITaxon:[0-9]+")
EXACT_TAXON_POOL = 1000
TAXON_LINE_MAX_BYTES = 1024 * 1024
LISTED, SPECIES_RANK, OTHER_RANK = 0, 1, 2
EXACT_ID_OR_NAME, EXACT_SYNONYM, EXACT_AMBIGUOUS_SYNONYM, PREFIX, SUBSTRING = 0, 1, 2, 3, 4
_MONDO_CURIE_RE = re.compile(r"^MONDO[:_]([0-9]+)$", re.IGNORECASE)
_CURIE_LIKE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*:[A-Za-z0-9_.-]+$")
_SHORT_ALLCAPS_RE = re.compile(r"^[A-Za-z]{1,5}$")
NON_DISEASE_STATE_LABELS = frozenset({
    "healthy",
    "normal",
    "control",
    "controls",
    "wild type",
    "wildtype",
    "wt",
    "none",
    "null",
    "n/a",
    "na",
    "uninfected",
    "non diseased",
    "nondiseased",
    "disease free",
    "naive",
    "naïve",
    "mock",
    "vehicle",
    "untreated",
    "sham",
    "baseline",
    "unknown",
    "not stated",
    "not reported",
    "unspecified",
    "unknown from v0 1",
})

CURATED_SYNONYM_BLOCKLIST = frozenset({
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
})
_GENE_TYPES = frozenset({"gene", "rna", "protein"})


def _normalize_synonym_guard(value: str) -> str:
    return re.sub(r"[\s\u2010-\u2015/_-]+", " ", value).strip().casefold()


def validate_curated_synonyms_doc(doc: Any, source_name: str = CURATED_SYNONYMS) -> dict[str, dict[str, Any]]:
    """Strictly validate a parsed curated_synonyms.yaml mapping, returning entries keyed by term id."""
    if not isinstance(doc, dict):
        raise RuntimeError(f"{source_name}: expected a YAML mapping")
    if doc.get("schema_version") != CURATED_SYNONYMS_SCHEMA_VERSION:
        raise RuntimeError(
            f"{source_name}: expected schema_version {CURATED_SYNONYMS_SCHEMA_VERSION!r}, got {doc.get('schema_version')!r}"
        )
    entries = doc.get("synonyms")
    if not isinstance(entries, list):
        raise RuntimeError(f"{source_name}: 'synonyms' must be a list")
    by_id: dict[str, dict[str, Any]] = {}
    seen_synonyms: dict[str, str] = {}
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise RuntimeError(f"{source_name}: synonyms[{idx}] must be a mapping")
        tid = entry.get("id")
        ttype = entry.get("type")
        add_syns = entry.get("add_synonyms")
        if not isinstance(tid, str) or not tid.strip() or any(c in tid for c in "\n\r\t"):
            raise RuntimeError(f"{source_name}: synonyms[{idx}].id must be a non-empty single-line string")
        tid = tid.strip()
        if tid in by_id:
            raise RuntimeError(f"{source_name}: duplicate id {tid!r}")
        if not isinstance(ttype, str) or not ttype.strip() or any(c in ttype for c in "\n\r\t"):
            raise RuntimeError(f"{source_name}: synonyms[{idx}].type must be a non-empty single-line string")
        ttype = ttype.strip()
        if not isinstance(add_syns, list) or not add_syns:
            raise RuntimeError(f"{source_name}: synonyms[{idx}].add_synonyms must be a non-empty list")
        cleaned_syns: list[str] = []
        for s_idx, syn in enumerate(add_syns):
            if not isinstance(syn, str) or not syn.strip() or any(c in syn for c in "\n\r\t"):
                raise RuntimeError(
                    f"{source_name}: synonyms[{idx}].add_synonyms[{s_idx}] must be a non-empty single-line string"
                )
            syn_clean = syn.strip()
            norm = _normalize_synonym_guard(syn_clean)
            if norm in CURATED_SYNONYM_BLOCKLIST:
                raise RuntimeError(f"{source_name}: blocklisted synonym {syn_clean!r} on {tid}")
            if len(syn_clean) <= 4:
                raise RuntimeError(
                    f"{source_name}: short synonym {syn_clean!r} (<= 4 chars) is disallowed on {tid} ({ttype})"
                )
            syn_key = syn_clean.casefold()
            if syn_key in seen_synonyms:
                raise RuntimeError(
                    f"{source_name}: colliding synonym {syn_clean!r} on {tid} (already claimed by {seen_synonyms[syn_key]})"
                )
            seen_synonyms[syn_key] = tid
            cleaned_syns.append(syn_clean)
        by_id[tid] = {"id": tid, "type": ttype, "add_synonyms": cleaned_syns}
    return by_id


def load_curated_synonyms(path: Path) -> dict[str, dict[str, Any]]:
    """Load and strictly validate registry/curated_synonyms.yaml, keyed by term id."""
    if path.is_symlink():
        raise RuntimeError(f"{path} is a symlink; refusing to read it")
    _require_plain_file(path)
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    return validate_curated_synonyms_doc(doc, path.name)


def is_non_disease_state_label(value: Any) -> bool:
    """Return True for empty, healthy, control, or non-diseased context.disease_state values."""
    if value is None or not isinstance(value, str):
        return True
    text = value.strip()
    if text.startswith("UNRESOLVED:"):
        text = text[len("UNRESOLVED:"):].strip()
    norm = re.sub(r"[\s_-]+", " ", text).strip().casefold()
    return not norm or norm in NON_DISEASE_STATE_LABELS


def is_short_disease_abbreviation(value: Any) -> bool:
    """Return True for bare short letter-only tokens (1-5 ASCII letters) like FAP, fap, MM, or BRCA."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if text.startswith("UNRESOLVED:"):
        text = text[len("UNRESOLVED:"):].strip()
    return bool(_SHORT_ALLCAPS_RE.fullmatch(text))

_CURATED_TAXA: dict[str, dict[str, Any]] = {
    "NCBITaxon:105023": {
        "id": "NCBITaxon:105023",
        "type": "taxon",
        "name": "Nothobranchius furzeri",
        "rank": "species",
        "source": "curated",
        "synonyms": ["killifish", "turquoise killifish", "African turquoise killifish"],
    },
}


@functools.lru_cache(maxsize=64)
def _find_repo_root_from(cur: Path, pkg_file: Path, cwd: Path | None = None) -> Path:
    for candidate in dict.fromkeys([cur, *cur.parents, *pkg_file.parents]):
        if (candidate / "registry" / "seed_terms.yaml").exists():
            return candidate
    if cwd is not None:
        for candidate in dict.fromkeys([cwd, *cwd.parents]):
            if (candidate / "registry" / "seed_terms.yaml").exists() and (candidate / "schema").is_dir():
                return candidate
    raise FileNotFoundError("Could not locate agents-for-biology repository root containing registry/seed_terms.yaml")


def find_repo_root(start: Path | None = None) -> Path:
    cur = (start or Path.cwd()).resolve()
    pkg_file = Path(__file__).resolve()
    cwd = Path.cwd().resolve() if start is not None else None
    return _find_repo_root_from(cur, pkg_file, cwd)


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.lower()))


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _require_plain_file(path: Path) -> None:
    if not path.is_file():
        raise FileNotFoundError(f"{path} is missing; it is committed with the repository")


def _validate_mondo_exact_synonyms_file(
    registry_dir: Path, manifest: dict[str, Any] | None = None
) -> Path:
    """Validate that mondo_exact_synonyms.tsv.gz is a non-symlink regular file matching its pinned SHA-256."""
    syn_path = registry_dir / MONDO_EXACT_SYNONYMS
    if syn_path.is_symlink():
        raise RuntimeError(f"{syn_path} is a symlink; refusing to read it")
    _require_plain_file(syn_path)
    if manifest is None:
        manifest_path = registry_dir / V1_MANIFEST
        if manifest_path.is_symlink():
            raise RuntimeError(f"{manifest_path} is a symlink; refusing to read it")
        if manifest_path.is_file():
            manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    if isinstance(manifest, dict) and "mondo_exact_synonyms" in manifest:
        block = manifest["mondo_exact_synonyms"]
        sha = block.get("sha256") if isinstance(block, dict) else None
        if (
            not isinstance(block, dict)
            or block.get("file") != MONDO_EXACT_SYNONYMS
            or not isinstance(sha, str)
            or not re.fullmatch(r"[0-9a-f]{64}", sha)
        ):
            raise RuntimeError(f"{V1_MANIFEST} has an invalid mondo_exact_synonyms block")
        expected_sha = sha
    else:
        expected_sha = MONDO_EXACT_SYNONYMS_SHA256
    got_sha = _sha256(syn_path)
    if got_sha != expected_sha:
        raise RuntimeError(
            f"{syn_path.name} does not match pinned sha256 ({got_sha} != {expected_sha})"
        )
    return syn_path


class LookupResult(list):
    """The records a lookup found, plus the notices it also printed to stderr."""

    def __init__(self, records=(), notices=()):
        super().__init__(records)
        self.notices: list[str] = list(notices)


def _load_orthologs(conn: sqlite3.Connection, registry_dir: Path, blocks: list[dict]) -> None:
    conn.executescript(
        """
        CREATE TABLE ortholog_files(id INTEGER PRIMARY KEY, file TEXT, taxon TEXT, source TEXT, release TEXT);
        CREATE TABLE orthologs(gene TEXT, human_gene TEXT, relation_type TEXT, ensembl_homology_type TEXT,
                               member_type TEXT, is_high_confidence INTEGER, goc_score REAL, wga_coverage REAL,
                               file_id INTEGER);
        """
    )

    def num(x: str) -> float | None:
        return float(x) if x not in ("", "NULL") else None

    for file_id, info in enumerate(blocks):
        path = registry_dir / info["file"]
        for field in ("taxon", "source", "release"):
            if not info.get(field):
                raise RuntimeError(f"the manifest block of {path.name} has no {field}")
        conn.execute("INSERT INTO ortholog_files VALUES (?,?,?,?,?)",
                     (file_id, info["file"], info["taxon"], info["source"], info["release"]))
        with gzip.open(path, "rt", encoding="utf-8") as f:
            header = f.readline().rstrip("\n").split("\t")
            if len(header) != 8 or not header[0].endswith("_gene") or not header[1].endswith("_gene"):
                raise RuntimeError(f"{path.name} has an unexpected header {header}")
            rows = []
            for line in f:
                r = dict(zip(header, line.rstrip("\n").split("\t")))
                rows.append((r[header[0]], r[header[1]], r["relation_type"], r["ensembl_homology_type"],
                             r["member_type"], int(r["is_high_confidence"]), num(r["goc_score"]),
                             num(r["wga_coverage"]), file_id))
        if len(rows) != info["relations"]:
            raise RuntimeError(f"{path.name} has {len(rows)} relations, the manifest says {info['relations']}")
        conn.executemany("INSERT INTO orthologs VALUES (?,?,?,?,?,?,?,?,?)", rows)
    conn.executescript(
        "CREATE INDEX orth_gene ON orthologs(gene); CREATE INDEX orth_human ON orthologs(human_gene);"
    )


def _load_parents(conn: sqlite3.Connection, registry_dir: Path, block: dict) -> None:
    conn.execute("CREATE TABLE term_parents(child_id TEXT, parent_id TEXT, relation TEXT)")
    path = registry_dir / block["file"]
    if path.is_symlink():
        raise RuntimeError(f"{path} is a symlink; refusing to read it")
    _require_plain_file(path)
    with gzip.open(path, "rt", encoding="utf-8") as f:
        header = f.readline().rstrip("\n").split("\t")
        if header != ["child_id", "parent_id", "relation"]:
            raise RuntimeError(f"{path.name} has an unexpected header {header}")
        rows: list[tuple[str, str, str]] = []
        for lineno, line in enumerate(f, start=2):
            cols = line.rstrip("\n").split("\t")
            if len(cols) != 3 or not cols[0] or not cols[1] or cols[2] not in PARENT_RELATIONS:
                raise RuntimeError(f"{path.name}:{lineno} has malformed parent edge {cols!r}")
            rows.append((cols[0], cols[1], cols[2]))
    if "relations" in block and len(rows) != block["relations"]:
        raise RuntimeError(f"{path.name} has {len(rows)} relations, the manifest says {block['relations']}")
    conn.executemany("INSERT INTO term_parents VALUES (?,?,?)", rows)
    conn.executescript(
        "CREATE INDEX term_parents_child ON term_parents(child_id);"
        "CREATE INDEX term_parents_parent ON term_parents(parent_id);"
    )


def _load_taxa(conn: sqlite3.Connection, path: Path, skip: set[str], listed: bool) -> dict[str, bool]:
    """Insert the taxon records of a file, except the IDs in skip; for the listed species' file returns
    ID -> is an alias, in file order (empty otherwise).
    tier orders matches of equal kind: listed species (those with a gene table), other species-rank taxa,
    other ranks."""
    seen: dict[str, bool] = {}
    taxa_rows: list[tuple[str, str]] = []
    key_rows: list[tuple[str, str, int, int]] = []

    def flush() -> None:
        conn.executemany("INSERT INTO taxa VALUES (?,?)", taxa_rows)
        conn.executemany("INSERT INTO taxon_keys VALUES (?,?,?,?)", key_rows)
        taxa_rows.clear()
        key_rows.clear()

    with open(path, "rb") as raw_f, gzip.GzipFile(fileobj=raw_f, mode="rb") as gz:
        while raw_line := gz.readline(TAXON_LINE_MAX_BYTES + 1):
            if len(raw_line) > TAXON_LINE_MAX_BYTES:
                raise RuntimeError(
                    f"{path.name}: taxon JSONL line exceeded {TAXON_LINE_MAX_BYTES} bytes"
                )
            line = raw_line.decode("utf-8").rstrip("\r\n")
            if not line:
                continue
            t = json.loads(line)
            if t["id"] in skip:
                continue
            if listed:
                seen[t["id"]] = "alias_of" in t
            tier = LISTED if listed else (SPECIES_RANK if t.get("rank") == "species" else OTHER_RANK)
            keys = {t["id"].lower(): EXACT_ID_OR_NAME, t["name"].lower(): EXACT_ID_OR_NAME}
            for syn in t["synonyms"]:
                keys.setdefault(syn.lower(), EXACT_SYNONYM)
            key_rows.extend((k, t["id"], r, tier) for k, r in keys.items())
            taxa_rows.append((t["id"], line))
            if len(taxa_rows) >= 50_000:
                flush()
    flush()
    return seen


def _build_index(registry_dir: Path, files: dict[str, Any], index: Path, digest: str) -> None:
    if not index.parent.exists():
        index.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(index.parent, 0o755)
    fd, tmp = tempfile.mkstemp(dir=index.parent, suffix=".tmp")
    os.close(fd)
    try:
        conn = sqlite3.connect(tmp)
        conn.executescript(
            """
            PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;
            CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE terms(seq INTEGER PRIMARY KEY, id TEXT UNIQUE, type TEXT, taxon TEXT, record TEXT);
            CREATE TABLE keys(key TEXT, seq INTEGER, rank INTEGER);
            CREATE TABLE taxa(id TEXT PRIMARY KEY, record TEXT);
            CREATE TABLE taxon_keys(key TEXT, id TEXT, rank INTEGER, tier INTEGER);
            """
        )

        term_rows: list[tuple[int, str, str, str | None, str]] = []
        key_rows: list[tuple[str, int, int]] = []
        gene_taxa: set[str] = set()

        def flush() -> None:
            conn.executemany("INSERT INTO terms VALUES (?,?,?,?,?)", term_rows)
            conn.executemany("INSERT INTO keys VALUES (?,?,?)", key_rows)
            term_rows.clear()
            key_rows.clear()

        curated_map = load_curated_synonyms(files["curated_synonyms"]) if files.get("curated_synonyms") else {}
        curated_syn_targets = {
            syn.lower(): cid
            for cid, centry in curated_map.items()
            for syn in centry["add_synonyms"]
        }
        matched_curated: set[str] = set()

        seq = 0
        for name in files["terms"]:
            with gzip.open(registry_dir / name, "rt", encoding="utf-8") as f:
                for line in f:
                    t = json.loads(line)
                    if curated_syn_targets:
                        existing_keys = [t["id"].lower(), t["name"].lower(), *(s.lower() for s in t["synonyms"]), *(s.lower() for s in t.get("ambiguous_synonyms", []))]
                        for k_low in existing_keys:
                            owner_id = curated_syn_targets.get(k_low)
                            if owner_id is not None and owner_id != t["id"]:
                                raise RuntimeError(
                                    f"{CURATED_SYNONYMS}: curated synonym {k_low!r} on {owner_id} collides with existing term {t['id']} ({t['name']})"
                                )
                    if t["id"] in curated_map:
                        centry = curated_map[t["id"]]
                        if centry["type"] != t["type"]:
                            raise RuntimeError(
                                f"{CURATED_SYNONYMS}: {t['id']} has type {centry['type']!r}, expected {t['type']!r}"
                            )
                        existing_lower = {t["name"].lower(), *(s.lower() for s in t["synonyms"])}
                        for syn in centry["add_synonyms"]:
                            if syn.lower() not in existing_lower:
                                t["synonyms"].append(syn)
                                existing_lower.add(syn.lower())
                        matched_curated.add(t["id"])
                    amb = t.pop("ambiguous_synonyms", [])
                    keys = {t["id"].lower(): EXACT_ID_OR_NAME, t["name"].lower(): EXACT_ID_OR_NAME}
                    for s in t["synonyms"]:
                        keys.setdefault(s.lower(), EXACT_SYNONYM)
                    for s in amb:
                        keys.setdefault(s.lower(), EXACT_AMBIGUOUS_SYNONYM)
                    key_rows.extend((k, seq, r) for k, r in keys.items())
                    term_rows.append((seq, t["id"], t["type"], t.get("taxon"), json.dumps(t, ensure_ascii=False)))
                    if t["type"] == "gene":
                        gene_taxa.add(t["taxon"])
                    seq += 1
                    if len(term_rows) >= 50_000:
                        flush()
        flush()
        unmatched_curated = set(curated_map) - matched_curated
        if unmatched_curated:
            raise RuntimeError(
                f"{CURATED_SYNONYMS} references unknown v1 term ID(s): {sorted(unmatched_curated)}"
            )
        conn.executescript(
            """
            CREATE INDEX keys_key ON keys(key);
            CREATE VIRTUAL TABLE keys_tri USING fts5(key, content='keys', tokenize='trigram');
            INSERT INTO keys_tri(rowid, key) SELECT rowid, key FROM keys;
            """
        )
        species_taxa = _load_taxa(conn, registry_dir / files["species_taxa"], set(), listed=True)
        if files["taxonomy"]:
            _load_taxa(conn, files["taxonomy"], species_taxa, listed=False)
        conn.execute("CREATE INDEX taxon_keys_key ON taxon_keys(key)")
        conn.execute("CREATE INDEX taxon_keys_tier ON taxon_keys(tier)")
        order = [tid for tid, aliased in species_taxa.items() if not aliased]
        unlisted = gene_taxa - set(order)
        if unlisted:
            raise RuntimeError(f"genes of {sorted(unlisted)} have no record in the species taxa file")
        gene_taxa = [tid for tid in order if tid in gene_taxa]
        _load_orthologs(conn, registry_dir, files["orthologs"])
        _load_parents(conn, registry_dir, files["parents"])
        conn.execute("INSERT INTO meta VALUES ('gene_taxa', ?)", (json.dumps(gene_taxa),))
        conn.execute("INSERT INTO meta VALUES ('taxonomy_loaded', ?)", ("1" if files["taxonomy"] else "0",))
        conn.execute("INSERT INTO meta VALUES ('snapshot_sha256_format', ?)", (digest,))
        conn.commit()
        conn.close()
        os.chmod(tmp, 0o644)
        os.replace(tmp, index)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _v1_files(manifest: dict[str, Any]) -> dict[str, Any]:
    """Files named by the manifest: the snapshot, the species gene files, the ortholog files, the taxonomy."""
    species = manifest.get("species_files", {}).values()
    return {
        "terms": [manifest["snapshot"]["file"], *(e["terms"]["file"] for e in species if e.get("terms"))],
        "orthologs": [manifest["orthologs"], *(e["orthologs"] for e in species if e.get("orthologs"))],
        "parents": manifest["parents"],
        "taxonomy": manifest["taxonomy"]["file"] if manifest.get("taxonomy") else None,
        "species_taxa": manifest["species_taxa"]["file"],
    }


def _inside_git_tree(path: Path) -> Path | None:
    for parent in (path, *path.parents):
        if (parent / ".git").exists():
            return parent
    return None


def validate_prior_value(val: Any, name: str) -> float:
    """Validate that a prior override or seed prior is a finite float in [0.0, 1.0]."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{name} must be a finite float in [0, 1], got {val!r}")
    fval = float(val)
    if not math.isfinite(fval) or not (0.0 <= fval <= 1.0):
        raise ValueError(f"{name} must be finite and in [0.0, 1.0], got {val!r}")
    return fval


def _resolve_index_path(registry_dir: Path, external_taxonomy: bool) -> Path:
    default_rel = V1_INDEX_WITH_TAXONOMY if external_taxonomy else V1_INDEX
    env_val = os.environ.get(INDEX_ENV, "").strip()
    if not env_val:
        return registry_dir / default_rel
    raw = Path(env_val).expanduser()
    if raw.is_symlink():
        raise RuntimeError(f"{INDEX_ENV} ({raw}) is a symlink; refusing to read it")
    if raw.exists():
        if raw.is_dir():
            index = raw / default_rel.name
        elif raw.is_file():
            if raw.suffix.lower() not in _SQLITE_SUFFIXES:
                raise RuntimeError(f"{INDEX_ENV} ({raw}) must be a folder or a .sqlite/.db file")
            index = raw
        else:
            raise RuntimeError(f"{INDEX_ENV} ({raw}) is neither a folder nor a regular file")
    elif raw.suffix.lower() in _SQLITE_SUFFIXES:
        index = raw
    else:
        index = raw / default_rel.name
    resolved = index.resolve()
    tree = _inside_git_tree(resolved.parent)
    if tree is not None:
        build_dir = (tree / "registry" / "build").resolve()
        if build_dir not in resolved.parents or resolved.suffix.lower() not in _SQLITE_SUFFIXES:
            raise RuntimeError(
                f"{INDEX_ENV} ({raw}) points inside a git working tree ({tree}); "
                "use a folder outside any repository or registry/build/"
            )
    return index


def _check_path_trust(path: Path, *, follow_symlinks: bool) -> None:
    st = os.stat(path) if follow_symlinks else os.lstat(path)
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise RuntimeError(
            f"{INDEX_ENV} ({path}) is not owned by the current user "
            f"(uid {st.st_uid} != {os.geteuid()}); refusing to trust it"
        )
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o022 != 0:
        raise RuntimeError(
            f"{INDEX_ENV} ({path}) is group- or world-writable (mode {oct(mode)}); refusing to trust it"
        )


def _check_index_trust(index: Path) -> None:
    if index.parent.exists():
        _check_path_trust(index.parent, follow_symlinks=True)
    if index.exists() or index.is_symlink():
        _check_path_trust(index, follow_symlinks=False)


REQUIRED_INDEX_TABLES = frozenset(
    {"meta", "terms", "keys", "taxa", "taxon_keys", "orthologs", "ortholog_files", "term_parents"}
)


def pinned_taxonomy_sha256(repo_root: Path | None = None) -> str:
    """Return the pinned SHA-256 hex digest for registry_v1_taxonomy.jsonl.gz from registry_v1_sources.yaml."""
    root = find_repo_root(repo_root)
    manifest_path = root / "registry" / V1_MANIFEST
    if manifest_path.is_symlink():
        raise RuntimeError(f"{manifest_path} is a symlink; refusing to read it")
    _require_plain_file(manifest_path)
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    tax_block = manifest.get("taxonomy") if isinstance(manifest, dict) else None
    sha = tax_block.get("sha256") if isinstance(tax_block, dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise RuntimeError(f"{manifest_path.name} has no valid pinned taxonomy sha256")
    return sha


def compute_v1_index_plan(
    registry_dir: Path, seed: Path, taxonomy_dir: Path | None = None
) -> dict[str, Any]:
    """Validate registry manifest/files and compute the expected index path and SHA-256 format digest."""
    manifest_path = registry_dir / V1_MANIFEST
    for p in (manifest_path, seed):
        if p.is_symlink():
            raise RuntimeError(f"{p} is a symlink; refusing to read it")
    _require_plain_file(manifest_path)
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    if "species_taxa" not in manifest:
        raise RuntimeError(f"{manifest_path.name} has no species_taxa block; it was built from a species list with no "
                           "taxonomy source. Add the taxonomy source to the species list and rebuild")
    if "parents" not in manifest:
        raise RuntimeError(f"{manifest_path.name} has no parents block; rebuild the registry to generate "
                           "ontology parent edges")
    files = _v1_files(manifest)
    expected = {manifest["snapshot"]["file"]: manifest["snapshot"]["sha256"],
                manifest["orthologs"]["file"]: manifest["orthologs"]["sha256"],
                manifest["species_taxa"]["file"]: manifest["species_taxa"]["sha256"]}
    pblock = manifest["parents"]
    if not isinstance(pblock, dict) or not pblock.get("file") or not pblock.get("sha256"):
        raise RuntimeError(f"{manifest_path.name} has an invalid parents block")
    expected[pblock["file"]] = pblock["sha256"]
    for e in manifest.get("species_files", {}).values():
        for block in (e.get("terms"), e.get("orthologs")):
            if block:
                expected[block["file"]] = block["sha256"]
    shas = {}
    for name, want in expected.items():
        p = registry_dir / name
        if p.is_symlink():
            raise RuntimeError(f"{p} is a symlink; refusing to read it")
        _require_plain_file(p)
        shas[name] = _sha256(p)
        if shas[name] != want:
            raise RuntimeError(f"{name} does not match the sha256 in {manifest_path.name}")
    if isinstance(manifest, dict) and "mondo_exact_synonyms" in manifest:
        _validate_mondo_exact_synonyms_file(registry_dir, manifest=manifest)

    tax_path: Path | None = None
    external_taxonomy = False
    tax_block = manifest.get("taxonomy")
    if tax_block:
        tax_name = tax_block["file"]
        local_tax = registry_dir / tax_name
        if taxonomy_dir is not None:
            candidate = Path(taxonomy_dir) / tax_name
            if candidate.is_symlink():
                raise RuntimeError(f"{candidate} is a symlink; refusing to read it")
            if not candidate.is_file():
                raise FileNotFoundError(f"{candidate} is missing")
            tax_path = candidate
            external_taxonomy = candidate.parent.resolve() != registry_dir.resolve()
        elif local_tax.is_symlink():
            raise RuntimeError(f"{local_tax} is a symlink; refusing to read it")
        elif local_tax.is_file():
            tax_path = local_tax
        elif (env_dir := os.environ.get(TAXONOMY_DIR_ENV)):
            candidate = Path(env_dir) / tax_name
            if candidate.is_symlink():
                raise RuntimeError(f"{candidate} is a symlink; refusing to read it")
            if not candidate.is_file():
                raise FileNotFoundError(f"{candidate} is missing ({TAXONOMY_DIR_ENV}={env_dir})")
            tax_path = candidate
            external_taxonomy = candidate.parent.resolve() != registry_dir.resolve()
        if tax_path is not None:
            tax_sha = _sha256(tax_path)
            if tax_sha != tax_block["sha256"]:
                raise RuntimeError(f"{tax_name} does not match the sha256 in {manifest_path.name}")
            shas[tax_name] = tax_sha

    files["taxonomy"] = tax_path
    files["orthologs"] = list(files["orthologs"])
    curated_path = registry_dir / CURATED_SYNONYMS
    if curated_path.is_symlink():
        raise RuntimeError(f"{curated_path} is a symlink; refusing to read it")
    if curated_path.exists():
        _require_plain_file(curated_path)
        load_curated_synonyms(curated_path)
        shas[CURATED_SYNONYMS] = _sha256(curated_path)
        files["curated_synonyms"] = curated_path
    elif isinstance(manifest, dict) and ("sources" in manifest or "curated_synonyms" in manifest):
        _require_plain_file(curated_path)
    else:
        files["curated_synonyms"] = None
    sha = shas[manifest["snapshot"]["file"]]
    digest = ":".join([*(shas[n] for n in sorted(shas)), f"format{INDEX_FORMAT}"])
    index = _resolve_index_path(registry_dir, external_taxonomy)
    return {
        "manifest": manifest,
        "files": files,
        "shas": shas,
        "snapshot_sha": sha,
        "digest": digest,
        "index_path": index,
        "external_taxonomy": external_taxonomy,
    }


def verify_index_file(index_path: Path, expected_digest: str) -> bool:
    """Return True if ``index_path`` is a valid, uncorrupted SQLite v1 index matching ``expected_digest``."""
    if index_path.is_symlink() or not index_path.is_file():
        return False
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{index_path}?mode=ro", uri=True, check_same_thread=False)
        qc = conn.execute("PRAGMA quick_check").fetchone()
        if not qc or qc[0] != "ok":
            return False
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if not REQUIRED_INDEX_TABLES.issubset(tables):
            return False
        row = conn.execute("SELECT v FROM meta WHERE k='snapshot_sha256_format'").fetchone()
        return bool(row and row[0] == expected_digest)
    except Exception:
        return False
    finally:
        if conn is not None:
            conn.close()


def _open_v1(registry_dir: Path, seed: Path, taxonomy_dir: Path | None = None) -> tuple[sqlite3.Connection, str]:
    plan = compute_v1_index_plan(registry_dir, seed, taxonomy_dir=taxonomy_dir)
    files = plan["files"]
    shas = plan["shas"]
    sha = plan["snapshot_sha"]
    digest = plan["digest"]
    index = plan["index_path"]
    if index.is_symlink():
        raise RuntimeError(f"{index} is a symlink; refusing to read it")
    if index.is_dir():
        raise RuntimeError(f"{index} is a directory; expected a SQLite index file")
    env_set = bool(os.environ.get(INDEX_ENV, "").strip())
    if env_set:
        _check_index_trust(index)
    for attempt in range(2):
        if index.exists():
            if env_set:
                _check_index_trust(index)
            conn = sqlite3.connect(f"file:{index}?mode=ro", uri=True, check_same_thread=False)
            row = conn.execute("SELECT v FROM meta WHERE k='snapshot_sha256_format'").fetchone()
            if row and row[0] == digest:
                if env_set:
                    print(f"registry index: {index} ({INDEX_ENV})", file=sys.stderr)
                return conn, sha
            conn.close()
        if attempt == 0:
            print(f"Indexing {len(shas)} registry files into {index} (once per change)...", file=sys.stderr)
            _build_index(registry_dir, files, index, digest)
    raise RuntimeError(f"Index {index} does not match {registry_dir} after rebuilding")


class _Terms(Mapping):
    """All terms by ID, backed by the seed and the v1 index."""

    def __init__(self, reg: "Registry"):
        self._reg = reg

    def __getitem__(self, term_id: str) -> dict[str, Any]:
        term = self._reg.get(term_id)
        if term is None:
            raise KeyError(term_id)
        return term

    def __contains__(self, term_id: object) -> bool:
        return isinstance(term_id, str) and self._reg.get(term_id) is not None

    def __len__(self) -> int:
        seed = self._reg._seed
        n_v1 = self._reg._db.execute("SELECT count(*) FROM terms").fetchone()[0]
        in_both = sum(1 for tid in seed if self._reg._db_get(tid, taxa=False) is not None)
        return len(seed) + n_v1 - in_both

    def __iter__(self) -> Iterator[str]:
        return (tid for tid, _ in self.items())

    def items(self) -> Iterator[tuple[str, dict[str, Any]]]:  # type: ignore[override]
        """Seed-only terms first, then v1 terms in snapshot order, so genes come after ontology terms
        (sdk.map_features lets later terms win a shared key)."""
        reg = self._reg
        in_v1 = {tid for tid in reg._seed if reg._db_get(tid, taxa=False) is not None}
        for tid, term in reg._seed.items():
            if tid not in in_v1:
                yield tid, term
        for tid, rec in reg._db.execute("SELECT id, record FROM terms ORDER BY seq"):
            yield tid, (reg.get(tid) if tid in in_v1 else json.loads(rec))

    def values(self) -> Iterator[dict[str, Any]]:  # type: ignore[override]
        return (t for _, t in self.items())


class Registry:
    _LOOKUP_CACHE_MAXSIZE = 50_000

    def __init__(
        self,
        data: dict[str, Any],
        v1: sqlite3.Connection,
        v1_sha256: str,
        *,
        taxonomy_db: sqlite3.Connection | None = None,
        registry_dir: Path | None = None,
    ):
        self.version: str = data["registry_version"]
        self._seed: dict[str, dict[str, Any]] = {t["id"]: t for t in data.get("terms", [])}
        self._db = v1
        self._taxonomy_db = taxonomy_db
        self._registry_dir: Path | None = registry_dir
        self._mondo_exact_synonyms_cache: dict[str, frozenset[str]] | None = None
        self._db_chembl_to_chebi_cache: dict[str, set[str]] | None = None
        self._crosswalk_chembl_to_chebi_cache: dict[str, str] | None = None
        self._db_get_cache: collections.OrderedDict[tuple[str, bool], str | None] = collections.OrderedDict()
        self._get_cache: collections.OrderedDict[str, dict[str, Any]] = collections.OrderedDict()
        self._gene_table_taxa_cache: tuple[str, ...] | None = None
        self._gene_table_taxa_set_cache: frozenset[str] | None = None
        self._taxonomy_loaded_cache: bool | None = None
        self._has_term_parents_table_cache: bool | None = None
        self.v1_snapshot_sha256 = v1_sha256
        self._label_conflicts = {
            tid for tid, t in self._seed.items()
            if (v1 := self._db_get(tid)) is not None and v1["name"].lower() != t["name"].lower()
        }
        self.terms: Mapping[str, dict[str, Any]] = _Terms(self)
        self.relations: list[dict[str, Any]] = data.get("relations", [])
        self.sex_marker_defaults: dict[str, dict[str, str]] = data.get("sex_marker_defaults", {})
        raw_priors = data.get("specificity_priors")
        if raw_priors is None:
            raw_priors = {}
        if not isinstance(raw_priors, dict):
            raise ValueError(f"specificity_priors must be a mapping, got {type(raw_priors).__name__}")
        prior_map = raw_priors["values"] if isinstance(raw_priors.get("values"), dict) else raw_priors
        self.specificity_priors: dict[str, float] = {
            str(k): validate_prior_value(v, f"specificity_priors[{k!r}]")
            for k, v in prior_map.items()
        }
        self.specificity_priors_is_placeholder: bool = True

    def close(self) -> None:
        """Clear per-instance lookup caches and close the SQLite index connection."""
        self._db_get_cache.clear()
        self._get_cache.clear()
        self._gene_table_taxa_cache = None
        self._gene_table_taxa_set_cache = None
        self._taxonomy_loaded_cache = None
        self._has_term_parents_table_cache = None
        self._mondo_exact_synonyms_cache = None
        self._db_chembl_to_chebi_cache = None
        self._crosswalk_chembl_to_chebi_cache = None
        self._db.close()
        if self._taxonomy_db is not None:
            self._taxonomy_db.close()

    @classmethod
    def load(
        cls,
        repo_root: Path | None = None,
        data_dir: Path | None = None,
        taxonomy_dir: Path | None = None,
        *,
        taxonomy_db: sqlite3.Connection | None = None,
    ) -> "Registry":
        """data_dir is the folder holding the v1 files and their manifest; default registry/ of the repository.
        taxonomy_dir (or A4B_TAXONOMY_DIR) optionally points to an external folder holding
        registry_v1_taxonomy.jsonl.gz."""
        root = find_repo_root(repo_root)
        seed = root / "registry" / "seed_terms.yaml"
        with open(seed, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        reg_dir = Path(data_dir) if data_dir else root / "registry"
        conn, digest = _open_v1(reg_dir, seed, taxonomy_dir=taxonomy_dir)
        return cls(data, conn, digest, taxonomy_db=taxonomy_db, registry_dir=reg_dir)

    def _db_get(self, term_id: str, taxa: bool = True) -> dict[str, Any] | None:
        key = (term_id, taxa)
        cache = self._db_get_cache
        if key in cache:
            cache.move_to_end(key)
            raw = cache[key]
            return json.loads(raw) if raw is not None else None
        row = self._db.execute("SELECT record FROM terms WHERE id=?", (term_id,)).fetchone()
        if row is None and taxa and term_id.startswith(TAXON_PREFIX):
            row = self._db.execute("SELECT record FROM taxa WHERE id=?", (term_id,)).fetchone()
            if row is None and self._taxonomy_db is not None:
                row = self._taxonomy_db.execute("SELECT record FROM taxa WHERE id=?", (term_id,)).fetchone()
        raw = row[0] if row else None
        cache[key] = raw
        if len(cache) > self._LOOKUP_CACHE_MAXSIZE:
            cache.popitem(last=False)
        return json.loads(raw) if raw is not None else None

    def v1_term(self, term_id: str) -> dict[str, Any] | None:
        """Return the v1 terms-table record if term_id exists in v1 (not seed-only, taxon, or label-conflicted)."""
        if term_id in self._label_conflicts:
            return None
        return self._db_get(term_id, taxa=False)

    def gene_table_taxa(self) -> list[str]:
        """Taxon IDs that have genes in this registry."""
        if self._gene_table_taxa_cache is None:
            self._gene_table_taxa_cache = tuple(
                json.loads(self._db.execute("SELECT v FROM meta WHERE k='gene_taxa'").fetchone()[0])
            )
            self._gene_table_taxa_set_cache = frozenset(self._gene_table_taxa_cache)
        return list(self._gene_table_taxa_cache)

    def taxonomy_loaded(self) -> bool:
        if self._taxonomy_loaded_cache is None:
            self._taxonomy_loaded_cache = (
                self._taxonomy_db is not None
                or self._db.execute("SELECT v FROM meta WHERE k='taxonomy_loaded'").fetchone()[0] == "1"
            )
        return self._taxonomy_loaded_cache

    def has_gene_table(self, taxon: str) -> bool:
        if self._gene_table_taxa_set_cache is None:
            self.gene_table_taxa()
        assert self._gene_table_taxa_set_cache is not None
        return taxon in self._gene_table_taxa_set_cache

    def _species_text(self) -> str:
        return ", ".join(f"{self.get(t)['name']} ({t})" for t in self.gene_table_taxa())

    def taxon_note(self, term_id: str) -> str | None:
        """Why an organism ID needs attention, or None. For an NCBITaxon ID that does not resolve: whether the
        NCBI Taxonomy file is not loaded (then only the listed species resolve, and they are named) or the ID is
        not in NCBI Taxonomy. For an alias, the message that says which species it is read as. For an ID that
        starts with NCBITaxon: and is not NCBITaxon:<digits>, that it is malformed. None for any other ID and
        for an organism that resolves as itself."""
        if not isinstance(term_id, str) or not term_id.startswith(TAXON_PREFIX):
            return None
        if not TAXON_ID_RE.fullmatch(term_id):
            return f"{term_id!r} is not written NCBITaxon:<digits>, so it cannot be an NCBI Taxonomy ID."
        term = self.get(term_id)
        if term is None:
            if self.taxonomy_loaded():
                return f"{term_id} is not an NCBI Taxonomy ID."
            return (f"{term_id} does not resolve because NCBI Taxonomy is not loaded in this registry. Without it "
                    f"only these species resolve: {self._species_text()}. Load the taxonomy file "
                    f"(taxonomy_dir or {TAXONOMY_DIR_ENV}) to resolve any organism.")
        return term.get("note")

    def _curated_taxon_records(self) -> dict[str, dict[str, Any]]:
        out = {tid: term for tid, term in self._seed.items() if term.get("type") == "taxon"}
        for tid, term in _CURATED_TAXA.items():
            out.setdefault(tid, term)
        return out

    def lookup_taxon(self, query: str, limit: int = 10, *, emit_notices: bool = True) -> LookupResult:
        """Organisms by NCBITaxon ID (a bare number is read as one), scientific name or synonym. Stages, in order:
        exact (case-insensitive); only when nothing matched exactly, for the species with a gene table, a whole
        word of one of their names (so "yeast" finds baker's yeast); name prefix. Within the exact stage: species
        with a gene table (or curated core organisms), then other species-rank taxa, then other ranks; then a
        scientific name before a synonym; then the scientific name alphabetically (the ID only if those are
        identical). Within the prefix stage: the same tiers, then the shorter matched name, then the matched name
        alphabetically, then the ID. The seed record of a taxon wins over the NCBI one as in get(). A query that
        finds nothing explains why in .notices when it is an NCBITaxon ID. An empty query returns nothing and says
        so."""
        q = query.strip().lower()
        if not q:
            out = LookupResult([], ["The query is empty, so no organism was looked up."])
            if emit_notices:
                for n in out.notices:
                    print(n, file=sys.stderr)
            return out
        if q.isdigit():
            q = f"{TAXON_PREFIX.lower()}{q}"
        ids: list[str] = []

        def add(rows) -> None:
            for tid in rows:
                if tid not in ids:
                    ids.append(tid)

        dbs = [self._db] if self._taxonomy_db is None else [self._db, self._taxonomy_db]
        curated = self._curated_taxon_records()

        exact_best: dict[str, tuple[int, int, str, str]] = {}
        for db in dbs:
            for tid, tier, rank, name in db.execute(
                "SELECT k.id, k.tier, k.rank, json_extract(t.record, '$.name') FROM taxon_keys k "
                "JOIN taxa t ON t.id = k.id WHERE k.key = ? LIMIT ?",
                (q, EXACT_TAXON_POOL),
            ):
                cand = (tier, rank, name.lower(), tid)
                if tid not in exact_best or cand < exact_best[tid]:
                    exact_best[tid] = cand
        for tid, term in curated.items():
            tname = term["name"]
            if q in (tid.lower(), tname.lower()):
                rank = EXACT_ID_OR_NAME
            elif q in {x.lower() for x in term.get("synonyms", [])}:
                rank = EXACT_SYNONYM
            else:
                continue
            cand = (LISTED, rank, tname.lower(), tid)
            if tid not in exact_best or cand < exact_best[tid]:
                exact_best[tid] = cand
        add(tid for tid, _ in sorted(exact_best.items(), key=lambda item: item[1]))

        if not ids:
            words = f" {_words(q)} "
            if words.strip():
                word_hits: list[tuple[str, str]] = []
                for db in dbs:
                    for key, tid in db.execute(
                        "SELECT key, id FROM taxon_keys WHERE tier = ? ORDER BY key, id", (LISTED,)
                    ):
                        if words in f" {_words(key)} ":
                            word_hits.append((key, tid))
                for tid, term in curated.items():
                    for key in (term["name"], *term.get("synonyms", [])):
                        low = key.lower()
                        if words in f" {_words(low)} ":
                            word_hits.append((low, tid))
                add(tid for _, tid in sorted(word_hits))

        if len(ids) < limit:
            prefix_best: dict[str, tuple[int, int, str, str]] = {}
            hi = q + "\U0010ffff"
            for db in dbs:
                for tid, tier, n, key in db.execute(
                    "SELECT id, tier, n, key FROM ("
                    "SELECT id, tier, length(key) AS n, key, row_number() OVER "
                    "(PARTITION BY id ORDER BY tier, length(key), key) AS best "
                    "FROM taxon_keys WHERE key >= ? AND key < ?) "
                    "WHERE best = 1 ORDER BY tier, n, key, id LIMIT ?",
                    (q, hi, limit),
                ):
                    cand = (tier, n, key, tid)
                    if tid not in prefix_best or cand < prefix_best[tid]:
                        prefix_best[tid] = cand
            for tid, term in curated.items():
                matches = [
                    k.lower()
                    for k in (tid, term["name"], *term.get("synonyms", []))
                    if k.lower().startswith(q)
                ]
                if matches:
                    best_key = min(matches, key=lambda k: (len(k), k))
                    cand = (LISTED, len(best_key), best_key, tid)
                    if tid not in prefix_best or cand < prefix_best[tid]:
                        prefix_best[tid] = cand
            add(tid for tid, _ in sorted(prefix_best.items(), key=lambda item: item[1]))

        out = LookupResult([self.get(tid) for tid in ids[:limit]])
        as_id = re.fullmatch(r"ncbitaxon:([0-9]+)", q)
        if not out and as_id:
            out.notices.append(self.taxon_note(TAXON_PREFIX + as_id[1]))
        elif not out and not self.taxonomy_loaded():
            out.notices.append(
                f"No organism matches '{query}'. NCBI Taxonomy is not loaded in this registry, so only "
                f"these species resolve: {self._species_text()}."
            )
        if emit_notices:
            for n in out.notices:
                print(n, file=sys.stderr)
        return out

    def get(self, term_id: str) -> dict[str, Any] | None:
        seed = self._seed.get(term_id)
        if seed is None:
            curated = _CURATED_TAXA.get(term_id)
            if curated is None:
                return self._db_get(term_id)
            v1 = self._db_get(term_id)
            if v1 is None:
                return copy.deepcopy(curated)
            syns = list(v1.get("synonyms", []))
            for syn in curated.get("synonyms", []):
                if syn not in syns and syn.lower() != v1["name"].lower():
                    syns.append(syn)
            return {**v1, "synonyms": syns}
        cache = self._get_cache
        if term_id in cache:
            cache.move_to_end(term_id)
            return copy.deepcopy(cache[term_id])
        v1 = self._db_get(term_id)
        if v1 is None or term_id in self._label_conflicts:
            result = seed
        else:
            syns = list(seed.get("synonyms", []))
            syns += [s for s in v1.get("synonyms", []) if s not in syns]
            result = {**seed, "synonyms": syns}
        cache[term_id] = copy.deepcopy(result)
        if len(cache) > self._LOOKUP_CACHE_MAXSIZE:
            cache.popitem(last=False)
        return copy.deepcopy(result)

    def exists(self, term_id: str, expected_types: set[str] | None = None) -> bool:
        term = self.get(term_id)
        if term is None:
            return False
        if expected_types and term["type"] not in expected_types:
            return False
        return True

    def _seed_rank(self, term: dict[str, Any], q: str) -> tuple[int, int] | None:
        tid, name = term["id"].lower(), term["name"].lower()
        keys = [tid, name, *(s.lower() for s in term.get("synonyms", []))]
        if q in (tid, name):
            return EXACT_ID_OR_NAME, len(q)
        if q in keys:
            return EXACT_SYNONYM, len(q)
        for rank, hit in ((PREFIX, lambda k: k.startswith(q)), (SUBSTRING, lambda k: q in k)):
            lens = [len(k) for k in keys if hit(k)]
            if lens:
                return rank, min(lens)
        return None

    @staticmethod
    def _rank_clause(rank: int, q: str) -> tuple[str, str, list[Any]] | None:
        if rank in (EXACT_ID_OR_NAME, EXACT_SYNONYM, EXACT_AMBIGUOUS_SYNONYM):
            return "keys k", "k.key = ? AND k.rank = ?", [q, rank]
        if rank == PREFIX:
            return "keys k", "k.key >= ? AND k.key < ?", [q, q + "\U0010ffff"]
        if len(q) >= 3:
            return "keys_tri JOIN keys k ON k.rowid = keys_tri.rowid", "keys_tri MATCH ?", ['"' + q.replace('"', '""') + '"']
        return None

    def term_types(self) -> list[str]:
        """The term types lookup can be restricted to, sorted. Taxa are found with lookup_taxon."""
        return sorted(({r[0] for r in self._db.execute("SELECT DISTINCT type FROM terms")}
                       | {t["type"] for t in self._seed.values()}) - {"taxon"})

    def _db_rank(self, rank: int, q: str, taxon: str | None, limit: int,
                 kind: str | None = None) -> list[tuple[str, int, str | None]]:
        """The best `limit` terms of each taxon (ontology terms form one group) at one match level, as
        (id, length of the shortest matching name, taxon)."""
        clause = self._rank_clause(rank, q)
        if clause is None:
            return []
        src, where, args = clause
        taxon_sql = " AND (t.taxon IS NULL OR t.taxon = ?)" if taxon else ""
        kind_sql = " AND t.type = ?" if kind else ""
        sql = (f"SELECT id, n, taxon FROM (SELECT id, n, taxon, row_number() OVER "
               f"(PARTITION BY taxon ORDER BY n, id) AS r FROM (SELECT t.id AS id, t.taxon AS taxon, "
               f"min(length(k.key)) AS n FROM {src} JOIN terms t ON t.seq = k.seq "
               f"WHERE {where}{taxon_sql}{kind_sql} GROUP BY t.id)) WHERE r <= ?")
        params = [*args, *([taxon] if taxon else []), *([kind] if kind else []), limit]
        return [(r[0], r[1], r[2]) for r in self._db.execute(sql, params)]

    def _has_other(self, rank: int, q: str, taxon: str | None, known: set[str], kind: str | None = None) -> bool:
        """Is there a term at this match level (of this type, when kind is given) that is not in known?"""
        for term in ((self.get(tid) for tid in self._seed) if kind else self._seed.values()):
            if kind and term["type"] != kind:
                continue
            if term["id"] not in known and not (taxon and term.get("taxon") and term["taxon"] != taxon):
                sr = self._seed_rank(term, q)
                if sr and sr[0] == rank:
                    return True
        clause = self._rank_clause(rank, q)
        if clause is None:
            return False
        src, where, args = clause
        taxon_sql = " AND (t.taxon IS NULL OR t.taxon = ?)" if taxon else ""
        kind_sql = " AND t.type = ?" if kind else ""
        excluded = known
        if kind:
            excluded = known | self._label_conflicts | {tid for tid, t in self._seed.items() if t["type"] != kind}
        marks = ",".join("?" * len(excluded))
        sql = (f"SELECT 1 FROM {src} JOIN terms t ON t.seq = k.seq WHERE {where}{taxon_sql}{kind_sql} "
               f"AND t.id NOT IN ({marks}) LIMIT 1")
        params = [*args, *([taxon] if taxon else []), *([kind] if kind else []), *excluded]
        return self._db.execute(sql, params).fetchone() is not None

    def lookup(self, query: str, taxon: str | None = None, limit: int = 10, kind: str | None = None) -> LookupResult:
        """Exact ID or name, then exact synonym, then a synonym several genes share (or another gene's
        symbol), then prefix, then substring. Within a level the shortest matching name or synonym comes
        first, then the ID. Terms without a taxon (ontology terms) pass any taxon filter. The three exact levels are
        always searched; prefix and substring only while fewer than limit candidates were found, and the notice
        says when they hold further candidates.

        With a taxon the best limit candidates are returned in that order. Without one they are taken in
        rounds: each species' best candidate (species in the order of the species list, human and mouse first),
        then each species' second best, and so on; ontology terms form a last group in every round.

        The result is a list that also carries .notices, the messages printed to stderr: the taxon has no gene
        table (whatever else matched), a taxon alias was read as its species, candidates were cut at limit or weaker
        match levels were not searched (naming the species with a candidate that is not shown), nothing matched, the
        query is empty. A taxon that is not NCBITaxon:<digits> raises ValueError.

        With a kind only terms of that type are searched, so limit counts terms of that type alone. A kind that is
        not one of term_types() raises ValueError."""
        notices: list[str] = []
        if kind == "taxon":
            raise ValueError("kind cannot be taxon; organisms are found with lookup-taxon")
        if kind is not None and kind not in self.term_types():
            raise ValueError(f"kind must be one of {', '.join(self.term_types())}, got {kind!r}")
        if taxon is not None:
            if not isinstance(taxon, str) or not TAXON_ID_RE.fullmatch(taxon):
                raise ValueError(f"taxon must be an NCBI Taxonomy ID written NCBITaxon:<digits>, got {taxon!r}")
            alias = self.get(taxon)
            if alias and alias.get("alias_of"):
                notices.append(alias["note"])
                taxon = alias["alias_of"]
            if not self.has_gene_table(taxon):
                known = self.get(taxon)
                label = f"{taxon} ({known['name']})" if known else taxon
                msg = (f"{label} has no gene table, so no gene of that species can be resolved; any result is "
                       "a term with no species.")
                if known or self.taxonomy_loaded():
                    msg += f" Species with gene tables: {self._species_text()}."
                if not known:
                    msg += f" {self.taxon_note(taxon)}"
                notices.append(msg)
        q = query.strip().lower()
        if not q:
            notices.append("The query is empty, so no term was looked up.")
            for n in notices:
                print(n, file=sys.stderr)
            return LookupResult([], notices)
        pool = limit + 1 + len(self._seed)
        found: dict[str, tuple[int, int]] = {}
        group: dict[str, str | None] = {}
        overflow = False
        unsearched: list[int] = []
        levels = (EXACT_ID_OR_NAME, EXACT_SYNONYM, EXACT_AMBIGUOUS_SYNONYM, PREFIX, SUBSTRING)
        for i, rank in enumerate(levels):
            hits: dict[str, tuple[int, str | None]] = {}
            for tid, n, tx in self._db_rank(rank, q, taxon, pool, kind):
                if tid in self._label_conflicts or (kind and self._seed.get(tid, {"type": kind})["type"] != kind):
                    continue
                hits[tid] = (n, tx)
            for term in ((self.get(tid) for tid in self._seed) if kind else self._seed.values()):
                if taxon and term.get("taxon") and term["taxon"] != taxon:
                    continue
                if kind and term["type"] != kind:
                    continue
                sr = self._seed_rank(term, q)
                if sr and sr[0] == rank:
                    hits[term["id"]] = (min(sr[1], hits.get(term["id"], (sr[1], None))[0]), term.get("taxon"))
            per_group = collections.Counter(tx for _, tx in hits.values())
            overflow = overflow or any(c > limit for c in per_group.values())
            for tid, (n, tx) in hits.items():
                if tid not in found:
                    found[tid] = (rank, n)
                    group[tid] = tx
            if len(found) >= limit and rank >= EXACT_AMBIGUOUS_SYNONYM:
                unsearched = [r for r in levels[i + 1:] if self._has_other(r, q, taxon, set(found), kind)]
                break
        ranked = sorted(found, key=lambda t: (*found[t], t))
        if taxon:
            out_ids = ranked[:limit]
        else:
            out_ids = self._one_per_species_first(ranked, group, limit)
        if len(out_ids) < len(found) or overflow or unsearched:
            shown = {group[t] for t in out_ids}
            missed = [self.get(t)["name"] for t in self.gene_table_taxa()
                      if any(group[c] == t for c in found) and t not in shown]
            more = f" Found but not shown for: {', '.join(missed)}." if missed else ""
            weaker = " Weaker matches (prefix, substring) exist and were not searched." if unsearched else ""
            how = ("best match level first" if taxon else "each species' best candidate first, species in the "
                   "order of the species list, then each species' second best, and so on")
            notices.append(f"'{query}' has more than {limit} candidates"
                           f"{f' with taxon {taxon} or no taxon' if taxon else ''}; showing {len(out_ids)}, {how}."
                           f"{more}{weaker} Raise limit{'' if taxon else ' or pass a taxon'} to see the rest.")
        out = LookupResult([self.get(tid) for tid in out_ids], notices)
        if not out:
            scope = f" with taxon {taxon} or no taxon" if taxon else ""
            of_kind = f" of type {kind}" if kind else ""
            others = " Terms of other types were not searched." if kind else ""
            out.notices.append(f"No registry term{of_kind} matches '{query}'. Searched {len(self.terms)} terms{scope} "
                               f"by ID, name and synonym.{others} Write it as UNRESOLVED:<text> if it is genuinely "
                               "absent.")
        for n in out.notices:
            print(n, file=sys.stderr)
        return out

    def _mondo_exact_synonyms(self) -> dict[str, frozenset[str]]:
        """Map lower-cased MONDO EXACT synonyms to their MONDO IDs from registry/mondo_exact_synonyms.tsv.gz."""
        if self._mondo_exact_synonyms_cache is not None:
            return self._mondo_exact_synonyms_cache
        reg_dir = self._registry_dir if self._registry_dir is not None else find_repo_root() / "registry"
        syn_path = reg_dir / MONDO_EXACT_SYNONYMS
        manifest_path = reg_dir / V1_MANIFEST
        if (
            not syn_path.exists()
            and not syn_path.is_symlink()
            and manifest_path.is_file()
            and not manifest_path.is_symlink()
        ):
            manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
            if isinstance(manifest, dict) and "mondo_exact_synonyms" not in manifest and "sources" not in manifest:
                # Minimal synthetic test manifests without sources/mondo_exact_synonyms have no synonym TSV.
                self._mondo_exact_synonyms_cache = {}
                return self._mondo_exact_synonyms_cache
        syn_path = _validate_mondo_exact_synonyms_file(reg_dir)
        by_syn: dict[str, set[str]] = {}
        with gzip.open(syn_path, "rt", encoding="utf-8") as f:
            header = f.readline().rstrip("\n").split("\t")
            if header != ["id", "synonym"]:
                raise RuntimeError(f"{syn_path.name} has unexpected header {header!r}")
            for line in f:
                parts = line.rstrip("\n").split("\t", 1)
                if len(parts) == 2:
                    mid, syn = parts
                    by_syn.setdefault(syn, set()).add(mid)
        self._mondo_exact_synonyms_cache = {k: frozenset(v) for k, v in by_syn.items()}
        return self._mondo_exact_synonyms_cache

    def resolve_disease_label(self, label: str, *, allow_short_abbrevs: bool = False) -> dict[str, Any] | None:
        """Resolve a free-text disease_state label unambiguously to a canonical MONDO disease term.

        Returns None for negative-control states (healthy/normal/control/wild-type/none/uninfected/non-diseased),
        empty strings, unknown CURIEs, or ambiguous labels matching more than one MONDO disease.
        Resolves strictly through canonical MONDO term names, curated seed synonyms, and MONDO EXACT synonyms
        (never MONDO RELATED/BROAD/NARROW synonyms, never prefix or substring matching). Short letter-only
        tokens (1-5 ASCII letters, e.g. FAP, fap, MM, BRCA, all) are rejected in the synonym pass unless
        explicitly curated in seed_terms.yaml or ``allow_short_abbrevs=True`` (used only for advisory
        checker marks); exact canonical MONDO names (e.g. AIDS, CADDS) always resolve.
        """
        if not isinstance(label, str) or is_non_disease_state_label(label):
            return None
        text = label.strip()
        if text.startswith("UNRESOLVED:"):
            text = text[len("UNRESOLVED:"):].strip()
        if is_non_disease_state_label(text):
            return None
        mondo_match = _MONDO_CURIE_RE.fullmatch(text)
        if mondo_match:
            term = self.get(f"MONDO:{mondo_match.group(1)}")
            return term if term is not None and term.get("type") == "disease" else None
        if _CURIE_LIKE_RE.fullmatch(text):
            return None
        is_short_abbrev = bool(_SHORT_ALLCAPS_RE.fullmatch(text))
        q = text.lower()
        q_norm = re.sub(r"[\s_]+", " ", q).strip()
        candidates = (q,) if q_norm == q else (q, q_norm)

        # Pass 1: exact canonical MONDO term name (exempt from short-token guard)
        name_seed_hits: set[str] = set()
        name_db_hits: set[str] = set()
        for term in self._seed.values():
            if term.get("type") != "disease" or not str(term.get("id", "")).startswith("MONDO:"):
                continue
            if term["name"].lower() in candidates:
                name_seed_hits.add(term["id"])
        marks = ",".join("?" * len(candidates))
        for (tid,) in self._db.execute(
            f"SELECT DISTINCT t.id FROM keys k JOIN terms t ON t.seq = k.seq "
            f"WHERE k.key IN ({marks}) AND k.rank = ? AND t.type = 'disease' AND t.id LIKE 'MONDO:%'",
            (*candidates, EXACT_ID_OR_NAME),
        ):
            if tid in self._label_conflicts:
                continue
            if tid in self._seed and self._seed[tid].get("type") != "disease":
                continue
            name_db_hits.add(tid)
        name_hits = name_seed_hits | name_db_hits
        if name_hits:
            if len(name_hits) == 1:
                return self.get(next(iter(name_hits)))
            return None

        # Pass 2: curated seed synonyms + MONDO EXACT synonyms only (never MONDO RELATED/BROAD/NARROW)
        seed_hits: set[str] = set()
        for term in self._seed.values():
            if term.get("type") != "disease" or not str(term.get("id", "")).startswith("MONDO:"):
                continue
            if any(s.lower() in candidates for s in term.get("synonyms", ())):
                seed_hits.add(term["id"])
        exact_index = self._mondo_exact_synonyms()
        mondo_exact_hits: set[str] = set()
        for cand in candidates:
            for tid in exact_index.get(cand, ()):
                if tid in self._label_conflicts:
                    continue
                if tid in self._seed and self._seed[tid].get("type") != "disease":
                    continue
                mondo_exact_hits.add(tid)
        hits = seed_hits | mondo_exact_hits
        if not hits:
            return None
        if is_short_abbrev and not allow_short_abbrevs and not seed_hits:
            return None
        if len(hits) == 1:
            return self.get(next(iter(hits)))
        if len(hits) > 1:
            return None
        return None

    def _one_per_species_first(self, ranked: list[str], group: dict[str, str | None], limit: int) -> list[str]:
        order = {t: i for i, t in enumerate(self.gene_table_taxa())}
        by_group: dict[str | None, list[str]] = {}
        for tid in ranked:
            by_group.setdefault(group[tid], []).append(tid)
        keys = sorted(by_group, key=lambda g: (g is None, order.get(g, len(order)), g or ""))
        picked: list[str] = []
        for i in range(max(map(len, by_group.values()), default=0)):
            picked += [by_group[g][i] for g in keys if i < len(by_group[g])]
        return picked[:limit]

    def orthologs_of(self, term_id: str) -> list[dict[str, Any]]:
        """Relations of the seed (ortholog_of and encodes), then the Ensembl Compara orthologs between a species
        of the gene tables and human, in either direction; when Compara covers an ortholog_of pair, the Compara
        record replaces the matching seed pair so pairs are not returned twice. A Compara record has the seed keys
        (target, subject, predicate, object, cardinality, source) plus release (source and release are those recorded
        for the ortholog file the pair is in, e.g. Ensembl Genomes Pan Compara for Arabidopsis), relation_type,
        ensembl_homology_type, member_type, is_high_confidence, goc_score and wga_coverage. subject is the non-human
        gene and object the human gene; relation_type and cardinality are seen from term_id (one2many, 1:n: term_id
        has several targets), so a one2many or many2many record is a weaker link than one2one. An unknown ID or a
        gene with no ortholog gives an empty list."""
        cols = "gene, human_gene, relation_type, ensembl_homology_type, member_type, is_high_confidence, " \
               "goc_score, wga_coverage, f.source, f.release"
        compara: list[dict[str, Any]] = []
        compara_pairs: set[frozenset[str]] = set()
        for side, other in (("gene", "human_gene"), ("human_gene", "gene")):
            for m, h, rel, label, member, hc, goc, wga, source, release in self._db.execute(
                    f"SELECT {cols} FROM orthologs JOIN ortholog_files f ON f.id = file_id "
                    f"WHERE {side} = ? ORDER BY {other}", (term_id,)):
                if side == "human_gene":
                    rel = {"one2many": "many2one", "many2one": "one2many"}.get(rel, rel)
                one, many = rel.split("2")
                compara.append({"target": h if side == "gene" else m, "subject": m, "predicate": "ortholog_of",
                                "object": h, "cardinality": f"{'1' if one == 'one' else 'n'}:{'1' if many == 'one' else 'n'}",
                                "source": source, "release": release,
                                "relation_type": rel, "ensembl_homology_type": label, "member_type": member,
                                "is_high_confidence": bool(hc), "goc_score": goc, "wga_coverage": wga})
                compara_pairs.add(frozenset((m, h)))
        seed = [
            r for r in self._seed_relations_of(term_id)
            if r["predicate"] != "ortholog_of" or frozenset((r["subject"], r["object"])) not in compara_pairs
        ]
        return seed + compara

    def _has_term_parents_table(self) -> bool:
        if self._has_term_parents_table_cache is None:
            row = self._db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='term_parents'"
            ).fetchone()
            self._has_term_parents_table_cache = row is not None
        return self._has_term_parents_table_cache

    @staticmethod
    def _normalise_parent_relations(relations: Iterable[str] | str | None) -> tuple[str, ...]:
        if relations is None:
            return tuple(sorted(PARENT_RELATIONS))
        rel_set = {relations} if isinstance(relations, str) else set(relations)
        if not rel_set or not rel_set.issubset(PARENT_RELATIONS):
            raise ValueError(
                f"relations must be a non-empty subset of {sorted(PARENT_RELATIONS)}, got {relations!r}"
            )
        return tuple(sorted(rel_set))

    def parents_of(
        self,
        term_id: str,
        relations: Iterable[str] | str | None = None,
    ) -> list[dict[str, Any]]:
        """Direct ontology parent edges for ``term_id`` (excluding self), sorted by ``(id, relation)``.

        ``relations`` filters to a non-empty subset of ``{'is_a', 'part_of'}`` (default: both).
        """
        rel_tuple = self._normalise_parent_relations(relations)
        if not isinstance(term_id, str) or not term_id:
            return []
        rel_set = set(rel_tuple)
        pairs: set[tuple[str, str]] = set()
        if self._has_term_parents_table():
            marks = ",".join("?" * len(rel_tuple))
            for pid, rel in self._db.execute(
                f"SELECT parent_id, relation FROM term_parents WHERE child_id = ? AND relation IN ({marks})",
                (term_id, *rel_tuple),
            ):
                if pid and pid != term_id:
                    pairs.add((pid, rel))
        for rel in self.relations:
            pred = rel.get("predicate")
            obj = rel.get("object")
            if pred in rel_set and rel.get("subject") == term_id and isinstance(obj, str) and obj and obj != term_id:
                pairs.add((obj, pred))
        out: list[dict[str, Any]] = []
        for pid, rel_name in sorted(pairs):
            term = self.get(pid)
            out.append({"id": pid, "relation": rel_name, "name": term["name"] if term else None})
        return out

    def ancestors_of(
        self,
        term_id: str,
        relations: Iterable[str] | str | None = None,
        max_depth: int | None = DEFAULT_ANCESTOR_MAX_DEPTH,
    ) -> list[dict[str, Any]]:
        """Cycle-safe BFS ancestors of ``term_id`` (excluding self), ordered child -> ... -> root by ``depth``.

        Each entry has ``id``, ``depth`` (1 for direct parents), ``relations`` (sorted relations reached at that
        minimum distance), and ``name``. ``max_depth`` caps traversal depth (``None`` for unbounded cycle-safe BFS).
        """
        rel_tuple = self._normalise_parent_relations(relations)
        if max_depth is not None:
            if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 0:
                raise ValueError(f"max_depth must be a non-negative integer or None, got {max_depth!r}")
            if max_depth == 0:
                return []
        if not isinstance(term_id, str) or not term_id:
            return []
        visited: set[str] = {term_id}
        frontier: list[str] = [term_id]
        out: list[dict[str, Any]] = []
        depth = 0
        while frontier and (max_depth is None or depth < max_depth):
            depth += 1
            next_rels: dict[str, set[str]] = {}
            for cur in frontier:
                for edge in self.parents_of(cur, relations=rel_tuple):
                    pid = edge["id"]
                    if pid in visited:
                        continue
                    next_rels.setdefault(pid, set()).add(edge["relation"])
            if not next_rels:
                break
            next_frontier: list[str] = []
            for pid in sorted(next_rels):
                visited.add(pid)
                next_frontier.append(pid)
                term = self.get(pid)
                out.append({
                    "id": pid,
                    "depth": depth,
                    "relations": sorted(next_rels[pid]),
                    "name": term["name"] if term else None,
                })
            frontier = next_frontier
        return out

    def cross_taxon_hits(self, raw_ids: Iterable[str], expected_taxon: str) -> dict[str, list[Any]]:
        """Check unresolved raw feature IDs against all taxa in the registry.

        Returns ``id_hits`` (exact canonical ID matches in another taxon) and
        ``other_taxon_names`` (name/synonym matches that exist only in other taxa).
        """
        raw_list = [str(x).strip() for x in raw_ids if str(x).strip()]
        if not raw_list:
            return {"id_hits": [], "other_taxon_names": []}

        unique_keys = sorted({r.lower() for r in raw_list})
        unique_set = set(unique_keys)
        id_hits_by_key: dict[str, tuple[str, str]] = {}
        same_taxon_keys: set[str] = set()
        other_taxa_by_key: dict[str, set[str]] = {}

        def _record(key_lower: str, tid: str, term_taxon: str) -> None:
            if tid.lower() == key_lower and term_taxon != expected_taxon:
                id_hits_by_key.setdefault(key_lower, (tid, term_taxon))
            if term_taxon == expected_taxon:
                same_taxon_keys.add(key_lower)
            else:
                other_taxa_by_key.setdefault(key_lower, set()).add(term_taxon)

        for term in self._seed.values():
            term_taxon = term.get("taxon")
            if not term_taxon:
                continue
            tid = term["id"]
            for cand in (tid, term["name"], *term.get("synonyms", ())):
                key_lower = str(cand).lower()
                if key_lower in unique_set:
                    _record(key_lower, tid, term_taxon)

        chunk_size = 400
        for i in range(0, len(unique_keys), chunk_size):
            chunk = unique_keys[i : i + chunk_size]
            marks = ",".join("?" * len(chunk))
            for key_lower, tid, term_taxon in self._db.execute(
                f"SELECT k.key, t.id, t.taxon FROM keys k JOIN terms t ON t.seq = k.seq "
                f"WHERE k.key IN ({marks}) AND k.rank <= ? AND t.taxon IS NOT NULL",
                (*chunk, EXACT_SYNONYM),
            ):
                _record(key_lower, tid, term_taxon)

        id_hits: list[tuple[str, str, str]] = []
        other_taxon_names: list[tuple[str, list[str]]] = []
        for raw in raw_list:
            key_lower = raw.lower()
            if key_lower in id_hits_by_key:
                tid, term_taxon = id_hits_by_key[key_lower]
                id_hits.append((raw, tid, term_taxon))
            elif key_lower in other_taxa_by_key and key_lower not in same_taxon_keys:
                other_taxon_names.append((raw, sorted(other_taxa_by_key[key_lower])))
        return {"id_hits": id_hits, "other_taxon_names": other_taxon_names}

    def _seed_relations_of(self, term_id: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for rel in self.relations:
            if rel["predicate"] in {"ortholog_of", "encodes"}:
                if rel["subject"] == term_id:
                    out.append({"target": rel["object"], **rel})
                elif rel["object"] == term_id:
                    out.append({"target": rel["subject"], **rel})
        return out

    def _extract_chembl_refs(self, term: dict[str, Any]) -> list[str]:
        refs: list[str] = []
        raw_values: list[Any] = [
            *term.get("synonyms", ()),
            term.get("chembl_id"),
            *(term.get("chembl_ids") or ()),
            *(term.get("xrefs") or ()),
        ]
        for raw in raw_values:
            if not isinstance(raw, str):
                continue
            s = raw.strip()
            if s.lower().startswith("chembl:chembl"):
                s = s.split(":", 1)[1]
            norm = normalise_chembl_id(s)
            if norm and CHEMBL_ID_RE.fullmatch(norm):
                refs.append(norm)
        return refs

    def _db_chembl_to_chebi_candidates(self) -> dict[str, set[str]]:
        if self._db_chembl_to_chebi_cache is not None:
            return self._db_chembl_to_chebi_cache
        candidates: dict[str, set[str]] = collections.defaultdict(set)
        for key, tid in self._db.execute(
            "SELECT k.key, t.id FROM keys k JOIN terms t ON t.seq = k.seq "
            "WHERE k.key >= 'chembl' AND k.key < 'chembm' AND k.rank IN (?,?,?) "
            "AND t.type = 'chemical' AND t.id LIKE 'CHEBI:%'",
            (EXACT_ID_OR_NAME, EXACT_SYNONYM, EXACT_AMBIGUOUS_SYNONYM),
        ):
            if tid in self._label_conflicts:
                continue
            if tid in self._seed and self._seed[tid].get("type") != "chemical":
                continue
            chebi_id = normalise_chebi_id(tid)
            chembl_id = normalise_chembl_id(key)
            if chebi_id and chembl_id and CHEMBL_ID_RE.fullmatch(chembl_id):
                candidates[chembl_id].add(chebi_id)
        self._db_chembl_to_chebi_cache = {k: set(v) for k, v in candidates.items()}
        return self._db_chembl_to_chebi_cache

    def _dir_chembl_crosswalk(self) -> dict[str, str]:
        if self._crosswalk_chembl_to_chebi_cache is not None:
            return self._crosswalk_chembl_to_chebi_cache
        merged: dict[str, str] = {}
        reg_dir = self._registry_dir
        if reg_dir is not None:
            for fname in ("chembl_chebi_crosswalk.tsv", "chembl_chebi_crosswalk.tsv.gz", "chembl_chebi_crosswalk.json"):
                cand = reg_dir / fname
                if cand.is_symlink():
                    raise RuntimeError(f"{cand} is a symlink; refusing to read it")
                if cand.exists():
                    cw = load_chembl_to_chebi_crosswalk(cand)
                    for chembl, chebi in cw.items():
                        prev = merged.get(chembl)
                        if prev is not None and prev != chebi:
                            raise RuntimeError(f"conflicting ChEMBL->ChEBI crosswalk entries for {chembl}: {prev} vs {chebi}")
                        merged[chembl] = chebi
        self._crosswalk_chembl_to_chebi_cache = merged
        return self._crosswalk_chembl_to_chebi_cache

    def chembl_to_chebi_map(self) -> dict[str, str]:
        """Return deterministic 1-to-1 CHEMBL<n> -> CHEBI:<n> mappings from seed, v1 terms, and registry crosswalks."""
        candidates: dict[str, set[str]] = {k: set(v) for k, v in self._db_chembl_to_chebi_candidates().items()}
        for tid, term in self._seed.items():
            if term.get("type") != "chemical":
                continue
            chebi_id = normalise_chebi_id(tid)
            if not chebi_id:
                continue
            for chembl_id in self._extract_chembl_refs(term):
                candidates.setdefault(chembl_id, set()).add(chebi_id)
        for chembl_id, chebi_id in self._dir_chembl_crosswalk().items():
            candidates.setdefault(chembl_id, set()).add(chebi_id)
        return {
            chembl_id: next(iter(chebis))
            for chembl_id, chebis in sorted(candidates.items())
            if len(chebis) == 1
        }

    def resolve_chembl_to_chebi(self, drug_id: str) -> str | None:
        """Map a ChEMBL drug ID to a canonical CHEBI:<n> ID when a unique mapping exists in the registry."""
        norm = normalise_chembl_id(drug_id)
        if not norm or not CHEMBL_ID_RE.fullmatch(norm):
            return None
        return self.chembl_to_chebi_map().get(norm)

    def chebi_to_chembl_ids(self, chebi_id: str) -> list[str]:
        """Return sorted ChEMBL IDs deterministically mapped to ``chebi_id`` in the registry."""
        norm = normalise_chebi_id(chebi_id)
        if not norm:
            return []
        return sorted(chembl for chembl, chebi in self.chembl_to_chebi_map().items() if chebi == norm)


_CHEMBL_MAP_CACHE: dict[tuple[str, ...], dict[str, str]] = {}


def load_chembl_to_chebi_from_registry_dir(
    registry_dir: str | Path | None = None,
    *,
    repo_root: Path | None = None,
) -> dict[str, str]:
    """Load deterministic ChEMBL->ChEBI mappings from a registry directory without building a SQLite index if absent."""
    if registry_dir is not None:
        reg_dir = Path(registry_dir)
        seed_path = reg_dir / "seed_terms.yaml"
    else:
        root = find_repo_root(repo_root or Path(__file__).resolve())
        reg_dir = root / "registry"
        seed_path = reg_dir / "seed_terms.yaml"

    if seed_path.is_symlink():
        raise RuntimeError(f"{seed_path} is a symlink; refusing to read it")
    _require_plain_file(seed_path)

    seed_sha = _sha256(seed_path)
    curated_path = reg_dir / CURATED_SYNONYMS
    if curated_path.is_symlink():
        raise RuntimeError(f"{curated_path} is a symlink; refusing to read it")
    curated_sha = _sha256(curated_path) if curated_path.is_file() else ""
    snap_path = reg_dir / V1_SNAPSHOT
    if snap_path.is_symlink():
        raise RuntimeError(f"{snap_path} is a symlink; refusing to read it")
    snap_sha = _sha256(snap_path) if snap_path.is_file() else ""
    cw_paths = [
        reg_dir / fn for fn in ("chembl_chebi_crosswalk.tsv", "chembl_chebi_crosswalk.tsv.gz", "chembl_chebi_crosswalk.json")
    ]
    cw_shas: list[str] = []
    for cp in cw_paths:
        if cp.is_symlink():
            raise RuntimeError(f"{cp} is a symlink; refusing to read it")
        cw_shas.append(_sha256(cp) if cp.is_file() else "")
    cache_key = (str(reg_dir.resolve()), seed_sha, curated_sha, snap_sha, *cw_shas)
    if cache_key in _CHEMBL_MAP_CACHE:
        return dict(_CHEMBL_MAP_CACHE[cache_key])

    manifest_path = reg_dir / V1_MANIFEST
    if manifest_path.is_file() and not manifest_path.is_symlink():
        plan = compute_v1_index_plan(reg_dir, seed_path)
        if verify_index_file(plan["index_path"], plan["digest"]):
            reg = Registry.load(repo_root=reg_dir.parent if registry_dir is None else None, data_dir=reg_dir)
            try:
                out = reg.chembl_to_chebi_map()
                _CHEMBL_MAP_CACHE[cache_key] = out
                return dict(out)
            finally:
                reg.close()

    candidates: dict[str, set[str]] = collections.defaultdict(set)
    seed_doc = yaml.safe_load(seed_path.read_text(encoding="utf-8")) or {}
    seed_terms = {t["id"]: t for t in seed_doc.get("terms", []) if isinstance(t, dict) and "id" in t}
    curated_map = load_curated_synonyms(curated_path) if curated_path.is_file() else {}

    def _collect(tid: str, term: dict[str, Any]) -> None:
        if term.get("type") != "chemical":
            return
        chebi = normalise_chebi_id(tid)
        if not chebi:
            return
        vals: list[Any] = [
            *term.get("synonyms", ()),
            term.get("chembl_id"),
            *(term.get("chembl_ids") or ()),
            *(term.get("xrefs") or ()),
        ]
        if tid in curated_map and curated_map[tid].get("type") == "chemical":
            vals.extend(curated_map[tid].get("add_synonyms", ()))
        for raw in vals:
            if not isinstance(raw, str):
                continue
            s = raw.strip()
            if s.lower().startswith("chembl:chembl"):
                s = s.split(":", 1)[1]
            norm = normalise_chembl_id(s)
            if norm and CHEMBL_ID_RE.fullmatch(norm):
                candidates[norm].add(chebi)

    for tid, term in seed_terms.items():
        _collect(tid, term)
    if snap_path.is_file():
        with gzip.open(snap_path, "rt", encoding="utf-8") as f:
            for line in f:
                if '"CHEBI:' not in line:
                    continue
                t = json.loads(line)
                tid = t.get("id")
                if not tid:
                    continue
                seed_t = seed_terms.get(tid)
                if seed_t is not None and seed_t.get("name", "").lower() != t.get("name", "").lower():
                    continue
                _collect(tid, t)
    for cp in cw_paths:
        if cp.is_file():
            for chembl, chebi in load_chembl_to_chebi_crosswalk(cp).items():
                candidates[chembl].add(chebi)

    out = {k: next(iter(v)) for k, v in sorted(candidates.items()) if len(v) == 1}
    _CHEMBL_MAP_CACHE[cache_key] = out
    return dict(out)
