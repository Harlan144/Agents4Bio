"""Build registry v1 (genes of the species in a species list, core ontologies, taxa) from pinned bulk downloads.

    python scripts/build_registry_v1.py download --sources-dir DIR [--species FILE]   # fetch pinned files (network, light)
    python scripts/build_registry_v1.py build --sources-dir DIR [--species FILE] [--out-dir DIR]   # parse (sbatch)
    python scripts/build_registry_v1.py taxonomy --sources-dir DIR --out-dir DIR [--species FILE]  # taxonomy alone (sbatch)

The species list (default registry/species.yaml) says which species get a gene table; adding a species is one
entry and a rebuild. `build` writes, under the output folder (default registry/):
    registry_v1_terms.jsonl.gz    ontology terms and the genes of core species, one term per line; Registry
                                  indexes it on first load
    species/<key>.terms.jsonl.gz  genes of each non-core species
    species/<key>.orthologs.tsv.gz  gene orthologs to the reference species from Ensembl Compara, one pair per line
    registry_v1_orthologs.tsv.gz  the same for the species whose list entry names this file
    registry_v1_taxonomy.jsonl.gz NCBI Taxonomy records, when the list names a taxonomy source (kept outside the
                                  repository; `taxonomy` builds or fetches this file alone)
    registry_v1_species_taxa.jsonl.gz  the taxonomy records of the listed species and their aliases, in list order;
                                  committed, so these organisms resolve without the full taxonomy file
    registry_v1_sources.yaml      per source: URL, release, retrieval date, sha256, licence, counts; per file: sha256
    registry_v1_exclusions.tsv.gz every source record that was dropped for a reason other than the
                                  subset rule, with the reason
    registry_v1_seed_check.tsv    each seed term compared with the same ID in the sources

Before parsing, every source file is compared with its recorded sha256: the one `download` wrote to
downloads.json and the one pinned in the committed registry_v1_sources.yaml (--pins). A source with neither, or a
file that differs from either, stops the build and names the file.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import gzip
import hashlib
import io
import json
import re
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
UA = "Python-urllib/3"
MAX_BYTES = 1_000_000_000
SPECIES_FILE = REPO / "registry" / "species.yaml"
CC_BY_4 = "CC BY 4.0"
ENSEMBL_LICENCE = ("No restrictions on use by Ensembl; some data may be subject to third-party constraints "
                   "(Ensembl disclaimer)")
NCBI_LICENCE = "NCBI places no restrictions on use or distribution (submitters may hold rights)"
PROVIDERS = {
    "ensembl": {"licence": ENSEMBL_LICENCE, "licence_url": "https://www.ensembl.org/info/about/legal/disclaimer.html"},
    "ensembl_plants": {"licence": ENSEMBL_LICENCE,
                       "licence_url": "https://plants.ensembl.org/info/about/legal/disclaimer.html"},
    "ncbi": {"licence": NCBI_LICENCE, "licence_url": "https://www.ncbi.nlm.nih.gov/home/about/policies/"},
}
LICENCE_CHECKED = "2026-12-02"
UNVERSIONED = "unversioned daily file; see retrieved and sha256"
COMPARA_RELEASE = "Ensembl 116 (Compara)"
ORTHOLOG_SOURCE = "Ensembl Compara"
ORTHOLOG_RELEASE = "Ensembl 116"
TAXONOMY_FILE = "registry_v1_taxonomy.jsonl.gz"
SPECIES_TAXA_FILE = "registry_v1_species_taxa.jsonl.gz"
PARENTS_FILE = "registry_v1_parents.tsv.gz"
PARENTS_COLUMNS = ["child_id", "parent_id", "relation"]
PARENT_RELATIONS = frozenset({"is_a", "part_of"})
PART_OF_TOKENS = frozenset({"part_of", "BFO:0000050"})
PINS_FILE = REPO / "registry" / "registry_v1_sources.yaml"

ONTOLOGY_SOURCES = [
    {"key": "uberon", "url": "https://github.com/obophenotype/uberon/releases/download/v2026-11-05/uberon-basic.obo",
     "licence": "CC BY 3.0", "licence_url": "obo header dcterms-license"},
    {"key": "cl", "url": "https://github.com/obophenotype/cell-ontology/releases/download/v2026-11-13/cl-basic.obo",
     "licence": CC_BY_4, "licence_url": "obo header terms:license"},
    {"key": "mondo", "url": "https://github.com/monarch-initiative/mondo/releases/download/v2026-12-01/mondo.obo",
     "licence": CC_BY_4, "licence_url": "obo header terms:license"},
    {"key": "obi", "url": "https://raw.githubusercontent.com/obi-ontology/obi/v2026-11-03/views/obi.obo",
     "licence": CC_BY_4, "licence_url": "obo header terms:license"},
    {"key": "efo", "url": "https://github.com/EBISPOT/efo/releases/download/v3.96.0/efo.obo",
     "licence": "Apache 2.0", "licence_url": "obo header terms:license"},
    {"key": "chebi", "url": "https://ftp.ebi.ac.uk/pub/databases/chebi/ontology/chebi.obo.gz",
     "licence": CC_BY_4, "licence_url": "https://www.ebi.ac.uk/chebi/aboutChebiForward.do"},
    {"key": "mp", "url": "https://github.com/mgijax/mammalian-phenotype-ontology/releases/download/v2026-11-18/mp.obo",
     "licence": CC_BY_4, "licence_url": "https://www.informatics.jax.org/mgihome/other/copyright.shtml"},
]
for _src in ONTOLOGY_SOURCES:
    _src["licence_checked"] = "2026-12-01"

# Ontology subset rules: native prefix only, not obsolete, plus the extra rule named here.
ONTOLOGIES = {
    "uberon": {"prefix": "UBERON", "type": "anatomy", "rule": "all UBERON terms"},
    "cl": {"prefix": "CL", "type": "cell_type", "rule": "all CL terms"},
    "mondo": {"prefix": "MONDO", "type": "disease", "rule": "all MONDO terms"},
    "obi": {"prefix": "OBI", "type": "assay", "rule": "OBI terms with is_a ancestor OBI:0000070 (assay)",
            "ancestor": "OBI:0000070"},
    "efo": {"prefix": "EFO", "type": "assay", "rule": "EFO terms with is_a ancestor OBI:0000070 (assay)",
            "ancestor": "OBI:0000070"},
    "chebi": {"prefix": "CHEBI", "type": "chemical", "rule": "ChEBI 3-star (manually curated) entities",
              "subset": "3:STAR"},
    "mp": {"prefix": "MP", "type": "phenotype", "rule": "all MP terms"},
}
KEEP_SCOPES = {"EXACT", "RELATED"}


def load_species(path: Path) -> dict:
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    keys = [sp["key"] for sp in cfg["species"]]
    taxa = [sp["taxon"] for sp in cfg["species"]]
    if len(set(keys)) != len(keys) or len(set(taxa)) != len(taxa):
        raise ValueError(f"{path}: species keys and taxon IDs must be unique")
    for sp in cfg["species"]:
        missing = [f for f in ("key", "taxon", "scientific_name", "ensembl_name", "core", "assembly", "release",
                               "provider", "gtf") if f not in sp]
        if missing:
            raise ValueError(f"{path}: species {sp.get('key')} lacks {missing}")
        if sp["provider"] not in PROVIDERS:
            raise ValueError(f"{path}: species {sp['key']} has unknown provider {sp['provider']}")
        if bool(sp.get("ncbi_gene_info")) != bool(sp.get("ncbi_id_from")):
            raise ValueError(f"{path}: species {sp['key']} needs ncbi_gene_info and ncbi_id_from together")
    ref = cfg["ortholog_reference"]
    if ref not in keys:
        raise ValueError(f"{path}: ortholog_reference {ref} is not a species key")
    for al in cfg.get("taxon_aliases", []):
        if al.get("species") not in keys or not al.get("taxon") or not al.get("note"):
            raise ValueError(f"{path}: taxon alias {al} needs taxon, note and a species key")
        if al["taxon"] in taxa:
            raise ValueError(f"{path}: alias {al['taxon']} is also a species taxon")
    return cfg


def _source(key: str, url: str, provider: str, release: str, **extra) -> dict:
    return {"key": key, "url": url, "release": release, "licence": PROVIDERS[provider]["licence"],
            "licence_url": PROVIDERS[provider]["licence_url"], "licence_checked": LICENCE_CHECKED, **extra}


def species_sources(cfg: dict) -> list[dict]:
    out = []
    for sp in cfg["species"]:
        k, prov = sp["key"], sp["provider"]
        note = {"licence_note": sp["licence_note"]} if sp.get("licence_note") else {}
        out.append(_source(f"ensembl_gtf_{k}", sp["gtf"], prov, f"{sp['release']} ({sp['assembly']})", **note))
        if sp.get("uniprot"):
            out.append(_source(f"ensembl_uniprot_{k}", sp["uniprot"], prov, sp["release"], **note))
        if sp.get("ncbi_gene_info"):
            out.append(_source(f"ncbi_gene_info_{k}", sp["ncbi_gene_info"], "ncbi", UNVERSIONED, **note))
        orth = sp.get("orthologs", {})
        for url in orth.get("urls", []):
            member = url.rsplit("/", 1)[1].split(".")[2].split("_")[0]
            out.append(_source(f"compara_{member}_{k}", url, "ensembl", orth.get("release", COMPARA_RELEASE),
                               subdir=f"compara/{sp['ensembl_name']}", species=k, **note))
    return out


def all_sources(cfg: dict) -> list[dict]:
    out = species_sources(cfg) + ONTOLOGY_SOURCES
    if cfg.get("taxonomy"):
        url = cfg["taxonomy"]["url"]
        out.append(_source("ncbi_taxonomy", url, "ncbi", "NCBI Taxonomy dump " + re.search(r"\d{4}-\d{2}-\d{2}", url)[0]))
    return out


def _path(sources_dir: Path, src: dict) -> Path:
    return sources_dir / "raw" / src.get("subdir", "") / src["url"].rsplit("/", 1)[1]


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def load_pins(path: Path | None) -> dict[str, str]:
    """Source key -> sha256 pinned in a registry_v1_sources.yaml; empty when the file does not exist."""
    if path is None or not path.is_file():
        return {}
    manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
    return {s["key"]: s["sha256"] for s in manifest.get("sources", []) if s.get("sha256")}


def verify_source(src: dict, path: Path, got: str, log: dict, pins: dict[str, str]) -> None:
    recorded = {"downloads.json": log.get(src["key"], {}).get("sha256"), "the pinned manifest": pins.get(src["key"])}
    recorded = {where: want for where, want in recorded.items() if want}
    if not recorded:
        raise RuntimeError(f"{path.name} ({src['key']}) has no recorded sha256 in downloads.json or the pinned "
                           "manifest; run the download step, which records it")
    for where, want in recorded.items():
        if got != want:
            raise RuntimeError(f"{path.name} ({src['key']}) has sha256 {got}, {where} records {want}; "
                               "the file changed since it was downloaded")


def _get(url: str) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=120) as r:
        return r.read()


def provider_checksum(src: dict, dest: Path) -> dict | None:
    """Compare the file with the checksum its provider publishes beside it: Ensembl's CHECKSUMS (BSD `sum`)
    or MD5SUM. Sources with no published checksum (NCBI Gene, NCBI Taxonomy archive, ontology releases)
    return None and are pinned by the sha256 recorded at build."""
    url = src["url"]
    if "ensembl" not in url:
        return None
    base, name = url.rsplit("/", 1)
    if "/homologies/" in url:
        kind, listing = "md5", base + "/MD5SUM"
    else:
        kind, listing = "sum", base + "/CHECKSUMS"
    for line in _get(listing).decode().splitlines():
        parts = line.split()
        if parts and parts[-1] == name:
            expected = parts[0]
            break
    else:
        raise RuntimeError(f"{listing} has no entry for {name}")
    if kind == "md5":
        h = hashlib.md5()
        with open(dest, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        got = h.hexdigest()
    else:
        got = subprocess.run(["sum", str(dest)], capture_output=True, text=True, check=True).stdout.split()[0]
        got, expected = str(int(got)), str(int(expected))
    if got != expected:
        raise RuntimeError(f"{dest.name}: {kind} {got} does not match the provider's {expected} in {listing}")
    return {"kind": kind, "value": expected, "listing": listing}


def download(sources_dir: Path, cfg: dict, only: str | None = None) -> None:
    log_path = sources_dir / "downloads.json"
    log = json.loads(log_path.read_text()) if log_path.exists() else {}
    for src in all_sources(cfg):
        if only and src["key"] != only:
            continue
        dest = _path(sources_dir, src)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            if src["key"] not in log:
                fetched = dt.date.fromtimestamp(dest.stat().st_mtime).isoformat()
                log[src["key"]] = {"retrieved": fetched, "bytes": dest.stat().st_size}
            print(f"have {dest.name}")
        else:
            head = urllib.request.Request(src["url"], method="HEAD", headers={"User-Agent": UA})
            with urllib.request.urlopen(head, timeout=60) as r:
                size = int(r.headers["Content-Length"])
            if size > MAX_BYTES:
                raise RuntimeError(f"{src['url']} is {size} bytes, over the 1 GB limit; fetch it by hand after review")
            tmp = dest.with_suffix(dest.suffix + ".part")
            with urllib.request.urlopen(urllib.request.Request(src["url"], headers={"User-Agent": UA}),
                                        timeout=600) as r, open(tmp, "wb") as out:
                while block := r.read(1 << 20):
                    out.write(block)
            if tmp.stat().st_size != size:
                raise RuntimeError(f"{src['url']}: got {tmp.stat().st_size} bytes, expected {size}")
            tmp.rename(dest)
            log[src["key"]] = {"retrieved": dt.date.today().isoformat(), "bytes": size, "sha256": sha256(dest)}
            print(f"fetched {dest.name} ({size} bytes)")
        if "sha256" not in log[src["key"]]:
            log[src["key"]]["sha256"] = sha256(dest)
        if "provider_checksum" not in log[src["key"]]:
            log[src["key"]]["provider_checksum"] = provider_checksum(src, dest)
        log_path.write_text(json.dumps(log, indent=2))


def _open_text(path: Path):
    if path.is_symlink():
        raise RuntimeError(f"{path} is a symlink; refusing to read it")
    if path.suffix == ".gz":
        return io.TextIOWrapper(gzip.open(path, "rb"), encoding="utf-8")
    return open(path, encoding="utf-8")


class Exclusions:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []
        self.counts: collections.Counter = collections.Counter()

    def add(self, source: str, record: str, reason: str) -> None:
        self.rows.append((source, record, reason))
        self.counts[(source, reason)] += 1


def parse_gtf(path: Path, taxon: str, assembly: str, release: str) -> tuple[dict[str, dict], dict]:
    genes: dict[str, dict] = {}
    unnamed = 0
    attr_re = re.compile(r'(\S+) "([^"]*)"')
    with _open_text(path) as f:
        for line in f:
            if line.startswith("#"):
                continue
            cols = line.rstrip("\n").split("\t")
            if cols[2] != "gene":
                continue
            attrs = dict(attr_re.findall(cols[8]))
            gid = attrs["gene_id"]
            name = attrs.get("gene_name")
            if not name:
                unnamed += 1
                name = gid
            genes[gid] = {"id": gid, "type": "gene", "taxon": taxon, "name": name, "assembly": assembly,
                          "biotype": attrs["gene_biotype"], "source": release, "synonyms": []}
    return genes, {"genes": len(genes), "genes_without_symbol_named_by_id": unnamed}


def add_gene_info(path: Path, key: str, genes: dict[str, dict], excl: Exclusions, id_from: list[str] | str,
                  release: str, nomenclature_dbs: list[str]) -> dict:
    """Add NCBI Gene symbols, synonyms and descriptions as synonyms of the Ensembl genes they point to.
    id_from names where a row carries its Ensembl gene ID: the dbXrefs prefixes in the list, or the LocusTag
    column when it is "locus_tag"."""
    stats = collections.Counter()
    label = "LocusTag" if id_from == "locus_tag" else "+".join(id_from)
    with _open_text(path) as f:
        header = f.readline().lstrip("#").rstrip("\n").split("\t")
        for line in f:
            row = dict(zip(header, line.rstrip("\n").split("\t")))
            stats["records"] += 1
            xrefs = row["dbXrefs"].split("|") if row["dbXrefs"] != "-" else []
            if id_from == "locus_tag":
                ens = [row["LocusTag"]] if row["LocusTag"] != "-" else []
            else:
                ens = [x.split(":", 1)[1] for x in xrefs if x.split(":", 1)[0] in id_from]
            if not ens:
                stats["records_without_ensembl_xref"] += 1
                continue
            extra = [row["Symbol"], row["description"], row["Full_name_from_nomenclature_authority"],
                     f"NCBIGene:{row['GeneID']}"]
            for field in ("Synonyms", "Other_designations"):
                if row[field] != "-":
                    extra += row[field].split("|")
            for x in xrefs:
                db = x.split(":", 1)[0]
                if db in nomenclature_dbs:
                    rest = x.split(":", 1)[1]
                    extra.append(rest if rest.startswith(db + ":") else x)
            for gid in ens:
                if gid not in genes:
                    excl.add(key, f"NCBIGene:{row['GeneID']}->{gid}", f"{label} gene ID not in {release} gene set")
                    continue
                stats["ensembl_links"] += 1
                genes[gid]["ncbi_linked"] = True
                genes[gid]["synonyms"].extend(s for s in extra if s and s != "-")
    return dict(stats)


def add_uniprot(path: Path, key: str, genes: dict[str, dict], excl: Exclusions, release: str) -> dict:
    stats = collections.Counter()
    with _open_text(path) as f:
        header = f.readline().rstrip("\n").split("\t")
        for line in f:
            row = dict(zip(header, line.rstrip("\n").split("\t")))
            if row["db_name"] != "Uniprot/SWISSPROT":
                continue
            gid = row["gene_stable_id"]
            if gid not in genes:
                excl.add(key, f"{row['xref']}->{gid}", f"gene not in {release} GTF")
                continue
            acc = row["xref"]
            syns = genes[gid]["synonyms"]
            if f"UniProt:{acc}" not in syns:
                stats["swissprot_links"] += 1
                syns.extend([acc, f"UniProt:{acc}"])
    return dict(stats)


ORTHOLOG_COLUMNS = ["{species}_gene", "{reference}_gene", "relation_type", "ensembl_homology_type", "member_type",
                    "is_high_confidence", "goc_score", "wga_coverage"]


def parse_compara(sources_dir: Path, cfg: dict, genes: dict[str, dict], excl: Exclusions,
                  meta: dict[str, dict]) -> dict[str, list[list[str]]]:
    """Gene pairs of each species with an ortholog table and the reference species (human), by species key. A
    dump holds an arbitrary subset of a genome's pairs (human-mouse pairs are in both the mouse and the human
    dump), so pairs are collected from every dump and deduplicated. relation_type is counted from the pairs
    themselves, as genes of the species per reference gene seen from the species side (one2many is one species
    gene and several reference genes); Ensembl's own label is kept beside it. A dump listed by a species other
    than the reference only supplies that species' pairs, since dumps from different Compara analyses can
    disagree on a pair."""
    species = {sp["key"]: sp for sp in cfg["species"]}
    ref = species[cfg["ortholog_reference"]]
    by_ens = {sp["ensembl_name"]: sp for sp in cfg["species"] if sp.get("orthologs") and sp is not ref}
    pairs: dict[str, dict[tuple[str, str], list[str]]] = {k: {} for k in (sp["key"] for sp in by_ens.values())}
    for src in species_sources(cfg):
        if not src["key"].startswith("compara_"):
            continue
        member = src["key"].split("_")[1]
        stats = collections.Counter()
        with _open_text(_path(sources_dir, src)) as f:
            header = f.readline().rstrip("\n").split("\t")
            for line in f:
                row = dict(zip(header, line.rstrip("\n").split("\t")))
                stats["rows"] += 1
                a, b = row["species"], row["homology_species"]
                if a in by_ens and b == ref["ensembl_name"]:
                    sp, m, h = by_ens[a], row["gene_stable_id"], row["homology_gene_stable_id"]
                elif a == ref["ensembl_name"] and b in by_ens:
                    sp, h, m = by_ens[b], row["gene_stable_id"], row["homology_gene_stable_id"]
                else:
                    continue
                sk = sp["key"]
                if src["species"] not in (sk, ref["key"]):
                    continue
                stats[f"{sk}_{ref['key']}_rows"] += 1
                label = row["homology_type"]
                if not label.startswith("ortholog_"):
                    excl.add(src["key"], f"{m}->{h}", f"homology type {label} is not an ortholog")
                    continue
                if (m not in genes or genes[m]["taxon"] != sp["taxon"]
                        or h not in genes or genes[h]["taxon"] != ref["taxon"]):
                    excl.add(src["key"], f"{m}->{h}", "gene not in the registry gene set for its species")
                    continue
                rec = [label, member, row["is_high_confidence"], row["goc_score"], row["wga_coverage"]]
                if (m, h) in pairs[sk]:
                    if pairs[sk][(m, h)] != rec:
                        raise RuntimeError(f"{m}->{h} appears twice with different data: {pairs[sk][(m, h)]} vs {rec}")
                    stats[f"{sk}_duplicate_pairs"] += 1
                    continue
                pairs[sk][(m, h)] = rec
                stats[f"{sk}_pairs_kept"] += 1
        meta[src["key"]]["counts"] = dict(stats)
    out = {}
    for sk, pr in pairs.items():
        n_h = collections.Counter(m for m, _ in pr)  # reference genes linked to each gene of the species
        n_m = collections.Counter(h for _, h in pr)  # genes of the species linked to each reference gene
        out[sk] = []
        for (m, h), (label, member, hc, goc, wga) in sorted(pr.items()):
            rel = ("one" if n_m[h] == 1 else "many") + "2" + ("one" if n_h[m] == 1 else "many")
            out[sk].append([m, h, rel, label, member, hc, goc, wga])
    return out


def mark_ambiguous(genes: dict[str, dict]) -> dict:
    """Within a taxon, a synonym that is another gene's symbol, or that several genes share, is ambiguous.
    Ambiguous synonyms stay searchable by lookup but are kept out of the term's `synonyms` field."""
    stats = collections.Counter()
    by_taxon: dict[str, list[dict]] = collections.defaultdict(list)
    for g in genes.values():
        by_taxon[g["taxon"]].append(g)
    for taxon, gs in by_taxon.items():
        names = collections.defaultdict(set)
        holders = collections.defaultdict(set)
        for g in gs:
            names[g["name"].lower()].add(g["id"])
            seen = {g["name"].lower(), g["id"].lower()}
            uniq = []
            for s in g["synonyms"]:
                k = s.lower()
                if k not in seen:
                    seen.add(k)
                    uniq.append(s)
            g["synonyms"] = uniq
            for s in uniq:
                holders[s.lower()].add(g["id"])
        stats[f"{taxon}_duplicate_symbols"] = sum(len(v) for v in names.values() if len(v) > 1)
        for g in gs:
            keep, amb = [], []
            for s in g["synonyms"]:
                k = s.lower()
                if (names.get(k, set()) - {g["id"]}) or len(holders[k]) > 1:
                    amb.append(s)
                else:
                    keep.append(s)
            g["synonyms"] = keep
            if amb:
                g["ambiguous_synonyms"] = amb
                stats[f"{taxon}_ambiguous_synonyms"] += len(amb)
    return dict(stats)


def parse_obo(path: Path):
    """Yield (header, None) once, then one dict per [Term] stanza."""
    header: dict[str, list[str]] = collections.defaultdict(list)
    stanza: dict[str, list[str]] | None = None
    kind = "header"
    with _open_text(path) as f:
        for raw in f:
            line = raw.rstrip("\n")
            if line.startswith("["):
                if kind == "header":
                    yield dict(header)
                elif kind == "Term" and stanza:
                    yield stanza
                kind = line.strip("[]")
                stanza = collections.defaultdict(list)
                continue
            if not line or line.startswith("!") or ":" not in line:
                continue
            tag, val = line.split(":", 1)
            target = header if kind == "header" else stanza
            if target is not None:
                target[tag].append(val.strip())
        if kind == "Term" and stanza:
            yield stanza


SYN_RE = re.compile(r'^"((?:[^"\\]|\\.)*)"\s+(\w+)(?:\s+([^\s\[]+))?\s*\[([^\]]*)\]')


def _ancestors(parents: dict[str, list[str]], tid: str, memo: dict[str, set[str]]) -> set[str]:
    if tid in memo:
        return memo[tid]
    memo[tid] = set()
    out: set[str] = set()
    for p in parents.get(tid, []):
        out.add(p)
        out |= _ancestors(parents, p, memo)
    memo[tid] = out
    return out


EFO_ID_RE = re.compile(r"^efo:EFO_(\d+)$")  # efo.obo writes its own IDs as efo:EFO_0022944


def _parse_obo_target(raw: str) -> str | None:
    parts = raw.split()
    if not parts:
        return None
    return EFO_ID_RE.sub(r"EFO:\1", parts[0])


def parse_ontology(path: Path, key: str, excl: Exclusions) -> tuple[list[dict], dict, dict]:
    spec = ONTOLOGIES[key]
    keep_part_of = spec["type"] == "anatomy"
    stanzas = parse_obo(path)
    header = next(stanzas)
    stats = collections.Counter()
    kept: dict[str, dict] = {}
    parents: dict[str, list[str]] = {}
    rel_edges: dict[str, list[tuple[str, str]]] = {}
    for st in stanzas:
        tid = EFO_ID_RE.sub(r"EFO:\1", st["id"][0])
        is_a_targets = [t for v in st.get("is_a", []) if (t := _parse_obo_target(v))]
        parents[tid] = is_a_targets
        edges: list[tuple[str, str]] = [(t, "is_a") for t in is_a_targets]
        if keep_part_of:
            for rel_line in st.get("relationship", []):
                parts = rel_line.split()
                if len(parts) >= 2 and parts[0] in PART_OF_TOKENS:
                    target = EFO_ID_RE.sub(r"EFO:\1", parts[1])
                    edges.append((target, "part_of"))
        rel_edges[tid] = edges
        if not tid.startswith(spec["prefix"] + ":"):
            stats["terms_with_other_prefix"] += 1
            continue
        if st.get("is_obsolete", ["false"])[0] == "true":
            stats["obsolete"] += 1
            continue
        if "name" not in st:
            excl.add(key, tid, "term has no name")
            continue
        if "subset" in spec and spec["subset"] not in st.get("subset", []):
            stats[f"not_in_subset_{spec['subset']}"] += 1
            continue
        syns = []
        for s in st.get("synonym", []):
            m = SYN_RE.match(s)
            if not m:
                excl.add(key, f"{tid} synonym {s[:80]}", "unparsed synonym line")
                continue
            text, scope, styp, xref = m.group(1).replace('\\"', '"'), m.group(2), m.group(3), m.group(4)
            if scope not in KEEP_SCOPES:
                stats[f"synonyms_dropped_scope_{scope}"] += 1
                continue
            if styp == "IUPAC:NAME" or xref.lower() == "iupac":
                stats["synonyms_dropped_iupac_name"] += 1
                continue
            syns.append(text)
        kept[tid] = {"id": tid, "type": spec["type"], "name": st["name"][0], "source": "",
                     "synonyms": list(dict.fromkeys(syns))}
    if "ancestor" in spec:
        memo: dict[str, set[str]] = {}
        anc = spec["ancestor"]
        for tid in list(kept):
            if tid != anc and anc not in _ancestors(parents, tid, memo):
                del kept[tid]
                stats[f"not_under_{anc}"] += 1
    parent_edges_set: set[tuple[str, str, str]] = set()
    for tid in kept:
        for target, rel in rel_edges.get(tid, ()):
            if target != tid:
                parent_edges_set.add((tid, target, rel))
    parent_edges = sorted(parent_edges_set)
    for _, _, rel in parent_edges:
        stats[f"parents_{rel}"] += 1
    version = (header.get("data-version") or ["?"])[0]
    lic = [v for k, vals in header.items() if k == "property_value" for v in vals if "license" in v.lower()]
    for t in kept.values():
        t["source"] = f"{key} {version}"
    stats["terms"] = len(kept)
    return (
        sorted(kept.values(), key=lambda t: t["id"]),
        dict(stats),
        {"data_version": version, "header_licence": lic, "parents": parent_edges},
    )


def seed_check(
    terms_by_id: dict[str, dict],
    loaded_scopes: set[str] | set[tuple[str, str]],
) -> list[tuple[str, ...]]:
    seed = yaml.safe_load((REPO / "registry" / "seed_terms.yaml").read_text(encoding="utf-8"))
    rows = []
    # Support both bare prefix sets and (prefix, type) scope pairs (e.g. EFO only loads assay terms).
    prefix_only = {s for s in loaded_scopes if isinstance(s, str)}
    typed_scopes = {s for s in loaded_scopes if isinstance(s, tuple)}
    loaded_prefixes = prefix_only | {p for p, _ in typed_scopes}
    for t in seed["terms"]:
        tid = t["id"]
        src = terms_by_id.get(tid)
        prefix = "ENS" if tid.startswith("ENS") else tid.split(":")[0]
        if src is None:
            if prefix in prefix_only or (prefix, t["type"]) in typed_scopes:
                status = "absent_from_sources"
            elif prefix in loaded_prefixes:
                status = "subset_not_loaded"
            else:
                status = "prefix_not_loaded"
            rows.append((tid, t["name"], "", status))
            continue
        same = t["name"].lower() == src["name"].lower()
        rows.append((tid, t["name"], src["name"], "match" if same else "label_differs"))
    return rows


TAXON_SYNONYM_CLASSES = {"synonym", "genbank synonym", "common name", "genbank common name", "equivalent name",
                         "acronym", "genbank acronym"}


def parse_taxonomy(path: Path, release: str, excl: Exclusions) -> tuple[list[dict], dict]:
    """One term per NCBI Taxonomy node: scientific name, rank, and the synonym, common-name, equivalent-name
    and acronym names. Authority, type material, includes, in-part and blast names are dropped and counted."""
    stats = collections.Counter()
    ranks: dict[str, str] = {}
    with zipfile.ZipFile(path) as z:
        with io.TextIOWrapper(z.open("nodes.dmp"), encoding="utf-8") as f:
            for line in f:
                cols = line.rstrip("\n").split("\t|\t")
                ranks[cols[0]] = cols[2]
        sci: dict[str, str] = {}
        syns: dict[str, list[str]] = collections.defaultdict(list)
        with io.TextIOWrapper(z.open("names.dmp"), encoding="utf-8") as f:
            for line in f:
                tid, name, _unique, cls = line.rstrip("\n").removesuffix("\t|").split("\t|\t")
                if cls == "scientific name":
                    sci[tid] = name
                elif cls in TAXON_SYNONYM_CLASSES:
                    syns[tid].append(name)
                else:
                    stats[f"names_dropped_class_{cls.replace(' ', '_')}"] += 1
    terms = []
    for tid in sorted(ranks, key=int):
        if tid not in sci:
            excl.add("ncbi_taxonomy", f"NCBITaxon:{tid}", "node has no scientific name")
            continue
        seen = {sci[tid].lower()}
        uniq = [x for x in syns.get(tid, []) if not (x.lower() in seen or seen.add(x.lower()))]
        terms.append({"id": f"NCBITaxon:{tid}", "type": "taxon", "name": sci[tid], "rank": ranks[tid],
                      "source": release, "synonyms": uniq})
        stats[f"rank_{ranks[tid].replace(' ', '_')}"] += 1
    stats["terms"] = len(terms)
    return terms, dict(stats)


def species_taxa_records(cfg: dict, taxa: list[dict]) -> list[dict]:
    """Taxonomy records of the listed species in list order, then each alias: the record of the aliased taxon
    with alias_of (the species whose gene table it stands for) and the note shown when it is used."""
    by_id = {t["id"]: t for t in taxa}
    species = {sp["key"]: sp for sp in cfg["species"]}
    out = [by_id[sp["taxon"]] for sp in cfg["species"]]
    for al in cfg.get("taxon_aliases", []):
        if al["taxon"] not in by_id:
            raise RuntimeError(f"alias {al['taxon']} is not in NCBI Taxonomy")
        out.append({**by_id[al["taxon"]], "alias_of": species[al["species"]]["taxon"], "note": al["note"]})
    return out


def write_species_taxa(out_dir: Path, cfg: dict, taxa: list[dict]) -> dict:
    path = out_dir / SPECIES_TAXA_FILE
    records = species_taxa_records(cfg, taxa)
    _write_gz_lines(path, _term_lines(records))
    return {"file": path.name, "sha256": sha256(path), "bytes": path.stat().st_size, "terms": len(records),
            "source": records[0]["source"]}


def build_taxonomy(sources_dir: Path, cfg: dict, out_dir: Path, pins: dict[str, str] | None = None,
                   pinned_manifest: Path | None = None) -> None:
    """Fetch the taxonomy archive if absent, check it against its recorded sha256, and write the taxonomy file and
    the species taxa file to out_dir. When the pinned manifest names them, the files must reproduce its sha256."""
    if not cfg.get("taxonomy"):
        raise ValueError("the species list names no taxonomy source")
    src = next(s for s in all_sources(cfg) if s["key"] == "ncbi_taxonomy")
    download(sources_dir, cfg, only="ncbi_taxonomy")
    log = json.loads((sources_dir / "downloads.json").read_text())
    path = _path(sources_dir, src)
    verify_source(src, path, sha256(path), log, pins or {})
    taxa, _ = parse_taxonomy(path, src["release"], Exclusions())
    out_dir.mkdir(parents=True, exist_ok=True)
    tax_path = out_dir / TAXONOMY_FILE
    _write_gz_lines(tax_path, _term_lines(taxa))
    block = write_species_taxa(out_dir, cfg, taxa)
    pinned = yaml.safe_load(pinned_manifest.read_text(encoding="utf-8")) if pinned_manifest and pinned_manifest.is_file() else {}
    for name, got, want in ((TAXONOMY_FILE, sha256(tax_path), pinned.get("taxonomy", {}).get("sha256")),
                            (SPECIES_TAXA_FILE, block["sha256"], pinned.get("species_taxa", {}).get("sha256"))):
        if want and got != want:
            raise RuntimeError(f"{name} has sha256 {got}, the pinned manifest records {want}")
    print(f"wrote {tax_path} ({len(taxa)} records) and {out_dir / SPECIES_TAXA_FILE} ({block['terms']} records)")


def _write_gz_lines(path: Path, lines) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
        for line in lines:
            gz.write(line.encode("utf-8"))


def _term_lines(terms):
    return (json.dumps(t, ensure_ascii=False, separators=(",", ":")) + "\n" for t in terms)


def _ortholog_block(path: Path, out_dir: Path, sp: dict, ref: dict, rows: list[list[str]], genes: dict) -> dict:
    sk, rk = sp["key"], ref["key"]
    linked = {g for row in rows for g in row[:2]}
    no_orth = collections.Counter(
        (sk if g["taxon"] == sp["taxon"] else rk) + "_" + ("protein_coding" if g["biotype"] == "protein_coding"
                                                         else "other_biotype")
        for g in genes.values() if g["taxon"] in (sp["taxon"], ref["taxon"]) and g["id"] not in linked)
    return {
        "file": path.relative_to(out_dir).as_posix(), "sha256": sha256(path), "bytes": path.stat().st_size,
        "source": sp["orthologs"].get("source", ORTHOLOG_SOURCE),
        "release": sp["orthologs"].get("release", ORTHOLOG_RELEASE), "taxon": sp["taxon"], "relations": len(rows),
        "by_relation_type": dict(sorted(collections.Counter(r[2] for r in rows).items())),
        "by_ensembl_homology_type": dict(sorted(collections.Counter(r[3] for r in rows).items())),
        "by_member_type": dict(sorted(collections.Counter(r[4] for r in rows).items())),
        "genes_with_orthologs": {
            sk: sum(1 for g in genes.values() if g["id"] in linked and g["taxon"] == sp["taxon"]),
            rk: sum(1 for g in genes.values() if g["id"] in linked and g["taxon"] == ref["taxon"])},
        "genes_without_ortholog": {
            sk: sum(n for k, n in no_orth.items() if k.startswith(sk + "_")),
            rk: sum(n for k, n in no_orth.items() if k.startswith(rk + "_")),
            f"{sk}_protein_coding": no_orth[f"{sk}_protein_coding"],
            f"{rk}_protein_coding": no_orth[f"{rk}_protein_coding"]},
    }


def load_species_genes(sources_dir: Path, sp: dict, by_key: dict[str, dict], meta: dict[str, dict],
                       excl: Exclusions) -> dict[str, dict]:
    """The genes of one species from its GTF, with the NCBI Gene and UniProt synonyms added."""
    k = sp["key"]
    gtf_key = f"ensembl_gtf_{k}"
    g, st = parse_gtf(_path(sources_dir, by_key[gtf_key]), sp["taxon"], sp["assembly"], sp["release"])
    meta[gtf_key]["counts"] = st
    if sp.get("ncbi_gene_info"):
        info_key = f"ncbi_gene_info_{k}"
        meta[info_key]["counts"] = add_gene_info(_path(sources_dir, by_key[info_key]), info_key, g, excl,
                                                 sp["ncbi_id_from"], sp["release"],
                                                 sp.get("ncbi_nomenclature_xrefs", []))
        if not meta[info_key]["counts"].get("ensembl_links"):
            raise RuntimeError(f"{info_key} links no NCBI Gene record to an Ensembl gene; check ncbi_id_from")
    if sp.get("uniprot"):
        up_key = f"ensembl_uniprot_{k}"
        meta[up_key]["counts"] = add_uniprot(_path(sources_dir, by_key[up_key]), up_key, g, excl, sp["release"])
    return g


def gene_order(genes: dict[str, dict]) -> list[dict]:
    """sdk.map_features lets the later of two terms win a shared symbol, so a gene that NCBI Gene links to
    Ensembl comes after an unlinked gene with the same symbol (mouse Ddit3 has two Ensembl IDs)."""
    return sorted(genes.values(), key=lambda t: (t["taxon"], t.pop("ncbi_linked", False), t["id"]))


def _write_parents_file(
    out_dir: Path,
    raw_edges: list[tuple[str, str, str]],
    kept_ids: set[str],
) -> dict:
    """Filter parent edges to imported ontology terms and write deterministic registry_v1_parents.tsv.gz."""
    rows = sorted({
        (child_id, parent_id, rel)
        for child_id, parent_id, rel in raw_edges
        if child_id in kept_ids and parent_id in kept_ids and child_id != parent_id and rel in PARENT_RELATIONS
    })
    path = out_dir / PARENTS_FILE
    lines = ["\t".join(PARENTS_COLUMNS) + "\n", *(f"{c}\t{p}\t{r}\n" for c, p, r in rows)]
    _write_gz_lines(path, lines)
    return {
        "file": path.name,
        "sha256": sha256(path),
        "bytes": path.stat().st_size,
        "relations": len(rows),
        "by_relation": dict(sorted(collections.Counter(r for _, _, r in rows).items())),
    }


def build_parents(
    sources_dir: Path,
    out_dir: Path,
    pins: dict[str, str] | None = None,
    manifest_path: Path | None = None,
) -> dict:
    """Parse all pinned ontology files, verify sha256s, write registry_v1_parents.tsv.gz, and optionally update manifest."""
    log_path = sources_dir / "downloads.json"
    log = json.loads(log_path.read_text(encoding="utf-8")) if log_path.is_file() else {}
    by_key = {src["key"]: src for src in ONTOLOGY_SOURCES}
    excl = Exclusions()
    kept_ids: set[str] = set()
    raw_parents: list[tuple[str, str, str]] = []
    for key in ONTOLOGIES:
        src = by_key[key]
        p = _path(sources_dir, src)
        if not p.exists():
            raise FileNotFoundError(f"{p} missing; run the download step first")
        verify_source(src, p, sha256(p), log, pins or {})
        terms, _st, hdr = parse_ontology(p, key, excl)
        kept_ids.update(t["id"] for t in terms)
        raw_parents.extend(hdr.get("parents", ()))
    block = _write_parents_file(out_dir, raw_parents, kept_ids)
    if manifest_path is not None:
        if manifest_path.is_symlink():
            raise RuntimeError(f"{manifest_path} is a symlink; refusing to modify it")
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise RuntimeError(f"{manifest_path} did not parse as a YAML mapping")
        manifest["parents"] = block
        manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return block


def build(sources_dir: Path, cfg: dict, out_dir: Path, pins: dict[str, str] | None = None) -> None:
    log = json.loads((sources_dir / "downloads.json").read_text())
    excl = Exclusions()
    manifest: dict = {"built": dt.date.today().isoformat(), "builder": "scripts/build_registry_v1.py", "sources": []}
    meta: dict[str, dict] = {}
    sources = all_sources(cfg)
    by_key = {src["key"]: src for src in sources}
    for src in sources:
        p = _path(sources_dir, src)
        if not p.exists():
            raise FileNotFoundError(f"{p} missing; run the download step first")
        got = sha256(p)
        verify_source(src, p, got, log, pins or {})
        meta[src["key"]] = {"url": src["url"], "file": p.name, "bytes": p.stat().st_size, "sha256": got,
                            "retrieved": log[src["key"]]["retrieved"], "release": src.get("release"),
                            "licence": src["licence"], "licence_source": src["licence_url"],
                            "licence_checked": src["licence_checked"]}
        if src.get("licence_note"):
            meta[src["key"]]["licence_note"] = src["licence_note"]
        if log[src["key"]].get("provider_checksum"):
            meta[src["key"]]["provider_checksum"] = log[src["key"]]["provider_checksum"]

    species = {sp["key"]: sp for sp in cfg["species"]}
    ref = species[cfg["ortholog_reference"]]
    genes: dict[str, dict] = {}
    for sp in cfg["species"]:
        g = load_species_genes(sources_dir, sp, by_key, meta, excl)
        clash = genes.keys() & g.keys()
        if clash:
            raise RuntimeError(f"{len(clash)} gene IDs of {sp['key']} are also in another species, e.g. {sorted(clash)[:5]}")
        genes.update(g)
    manifest["gene_synonym_ambiguity"] = mark_ambiguous(genes)

    taxa: list[dict] = []
    if cfg.get("taxonomy"):
        tax_src = by_key["ncbi_taxonomy"]
        taxa, tax_stats = parse_taxonomy(_path(sources_dir, tax_src), tax_src["release"], excl)
        meta["ncbi_taxonomy"]["counts"] = tax_stats
        names = {t["id"]: t["name"] for t in taxa}
        for sp in cfg["species"]:
            if names.get(sp["taxon"]) != sp["scientific_name"]:
                raise RuntimeError(f"species {sp['key']}: {sp['taxon']} is {names.get(sp['taxon'])!r} in NCBI "
                                   f"Taxonomy, the species list says {sp['scientific_name']!r}")

    onto_terms: list[dict] = []
    raw_parents: list[tuple[str, str, str]] = []
    for key in ONTOLOGIES:
        terms, st, hdr = parse_ontology(_path(sources_dir, by_key[key]), key, excl)
        meta[key]["release"] = hdr["data_version"]
        meta[key]["header_licence"] = hdr["header_licence"]
        meta[key]["subset_rule"] = ONTOLOGIES[key]["rule"] + "; native prefix only; obsolete terms dropped; " \
            "EXACT and RELATED synonyms only, IUPAC systematic names dropped"
        meta[key]["counts"] = st
        onto_terms.extend(terms)
        raw_parents.extend(hdr.get("parents", ()))

    ordered_genes = gene_order(genes)
    core_taxa = {sp["taxon"] for sp in cfg["species"] if sp["core"]}
    core_genes = [g for g in ordered_genes if g["taxon"] in core_taxa]
    all_terms = onto_terms + core_genes
    species_genes = {sp["key"]: [g for g in ordered_genes if g["taxon"] == sp["taxon"]]
                     for sp in cfg["species"] if not sp["core"]}
    ids = [t["id"] for t in all_terms + [g for gs in species_genes.values() for g in gs]]
    if len(ids) != len(set(ids)):
        dup = [i for i, n in collections.Counter(ids).items() if n > 1]
        raise RuntimeError(f"{len(dup)} IDs appear in more than one source, e.g. {dup[:5]}")

    snap = out_dir / "registry_v1_terms.jsonl.gz"
    _write_gz_lines(snap, _term_lines(all_terms))
    parents_block = _write_parents_file(out_dir, raw_parents, {t["id"] for t in onto_terms})

    ortholog_rows = parse_compara(sources_dir, cfg, genes, excl, meta)
    species_files: dict[str, dict] = {}
    orthologs_block = None
    for sp in cfg["species"]:
        k = sp["key"]
        entry: dict = {}
        if not sp["core"]:
            tpath = out_dir / "species" / f"{k}.terms.jsonl.gz"
            _write_gz_lines(tpath, _term_lines(species_genes[k]))
            entry["taxon"] = sp["taxon"]
            entry["terms"] = {"file": tpath.relative_to(out_dir).as_posix(), "sha256": sha256(tpath),
                              "bytes": tpath.stat().st_size, "genes": len(species_genes[k])}
        if sp.get("orthologs") and sp is not ref:
            rows = ortholog_rows[k]
            opath = out_dir / sp["orthologs"].get("file", f"species/{k}.orthologs.tsv.gz")
            header = [c.format(species=k, reference=ref["key"]) for c in ORTHOLOG_COLUMNS]
            _write_gz_lines(opath, ("\t".join(r) + "\n" for r in [header, *rows]))
            block = _ortholog_block(opath, out_dir, sp, ref, rows, genes)
            if block["file"] == "registry_v1_orthologs.tsv.gz":
                orthologs_block = block
            else:
                entry["orthologs"] = block
        if entry:
            species_files[k] = entry
    if orthologs_block is None:
        raise RuntimeError("no species names registry_v1_orthologs.tsv.gz as its ortholog file")

    if taxa:
        tax_path = out_dir / TAXONOMY_FILE
        _write_gz_lines(tax_path, _term_lines(taxa))
        manifest["taxonomy"] = {"file": tax_path.name, "sha256": sha256(tax_path), "bytes": tax_path.stat().st_size,
                                "terms": len(taxa), "source": meta["ncbi_taxonomy"]["release"]}
        manifest["species_taxa"] = write_species_taxa(out_dir, cfg, taxa)

    with open(out_dir / "registry_v1_exclusions.tsv.gz", "wb") as raw, \
            gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
        gz.write(b"source\trecord\treason\n")
        for row in excl.rows:
            gz.write(("\t".join(row) + "\n").encode("utf-8"))

    terms_by_id = {t["id"]: t for t in all_terms}
    loaded = {(spec["prefix"], spec["type"]) for spec in ONTOLOGIES.values()} | {("ENS", "gene")}
    rows = seed_check(terms_by_id, loaded)
    with open(out_dir / "registry_v1_seed_check.tsv", "w", encoding="utf-8") as f:
        f.write("id\tseed_name\tsource_name\tstatus\n")
        for r in rows:
            f.write("\t".join(r) + "\n")

    type_counts = collections.Counter(t["type"] for t in all_terms)
    manifest["snapshot"] = {"file": snap.name, "sha256": sha256(snap), "bytes": snap.stat().st_size,
                            "terms": len(all_terms), "terms_by_type": dict(sorted(type_counts.items())),
                            "genes_by_taxon": dict(collections.Counter(g["taxon"] for g in core_genes))}
    manifest["parents"] = parents_block
    manifest["orthologs"] = orthologs_block
    if species_files:
        manifest["species_files"] = species_files
    manifest["exclusions"] = {f"{s}: {r}": n for (s, r), n in sorted(excl.counts.items())}
    manifest["seed_check"] = dict(collections.Counter(r[3] for r in rows))
    manifest["sources"] = [{"key": k, **v} for k, v in meta.items()]
    (out_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True),
                                                      encoding="utf-8")
    print(json.dumps({k: manifest[k] for k in ("snapshot", "orthologs", "exclusions", "seed_check")}, indent=2))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=["download", "build", "taxonomy", "parents"])
    ap.add_argument("--sources-dir", required=True, type=Path)
    ap.add_argument("--species", type=Path, default=SPECIES_FILE, help="species list (default registry/species.yaml)")
    ap.add_argument("--out-dir", type=Path, default=None,
                    help="build: where to write the registry files (default registry/); taxonomy: required, "
                         "a folder outside the repository")
    ap.add_argument("--pins", type=Path, default=PINS_FILE,
                    help="manifest whose recorded sha256 each source file must match (default registry/"
                         "registry_v1_sources.yaml)")
    ap.add_argument("--update-manifest", action="store_true",
                    help="parents: update the parents block in --pins manifest")
    args = ap.parse_args()
    cfg = load_species(args.species.resolve())
    pins = load_pins(args.pins.resolve())
    if args.step == "download":
        download(args.sources_dir.resolve(), cfg)
    elif args.step == "taxonomy":
        if args.out_dir is None:
            ap.error("taxonomy needs --out-dir, a folder outside the repository")
        build_taxonomy(args.sources_dir.resolve(), cfg, args.out_dir.resolve(), pins, args.pins.resolve())
    elif args.step == "parents":
        out_dir = (args.out_dir or REPO / "registry").resolve()
        manifest_path = args.pins.resolve() if args.update_manifest else None
        block = build_parents(args.sources_dir.resolve(), out_dir, pins, manifest_path=manifest_path)
        print(json.dumps(block, indent=2))
    else:
        build(args.sources_dir.resolve(), cfg, (args.out_dir or REPO / "registry").resolve(), pins)


if __name__ == "__main__":
    sys.exit(main())
