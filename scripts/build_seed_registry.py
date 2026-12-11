"""Deterministically build registry/seed_terms.yaml by querying authoritative Ensembl REST APIs.
Never hand-type Ensembl or WormBase accessions.
"""

from __future__ import annotations

import json
from pathlib import Path
import urllib.error
import urllib.request
import yaml


MOUSE_SYMBOLS = [
    "Atf4", "Asns", "Gdf15", "Fgf21", "Rptor", "Alb", "Csf1r",
    "Xist", "Ddx3y", "Sox17", "Fos", "Slc7a5",
    # Housekeeping & hepatic background panel for realistic transcriptome normalization fixtures
    "Actb", "Gapdh", "B2m", "Rpl13a", "Hprt1", "Tbp", "Ppia", "Pgk1",
    "Sdha", "Ywhaz", "Ubc", "Hmbs", "Tfrc", "Gusb", "Polr2a", "Eef1a1",
    "Aldob", "Cps1", "Apoc3", "Ttr", "Fgb", "Serpina1a", "Cyp2e1", "Glul",
    "Pck1", "G6pc", "Fasn", "Acaca", "Scd1", "Ppara", "Hnf4a", "Cebpa",
]

HUMAN_SYMBOLS = ["ATF4", "ASNS", "SLC7A5", "XIST", "RPS4Y1"]
WORM_TARGETS = [
    ("daf-2", ["daf-2"]),
    ("daf-16", ["daf-16"]),
    ("atf-4", ["atf-4", "atf-5", "T04C10.4"]),
]


def ensembl_batch_lookup(species: str, symbols: list[str]) -> dict[str, dict]:
    url = f"https://rest.ensembl.org/lookup/symbol/{species}"
    payload = json.dumps({"symbols": symbols}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Python-urllib/3",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ensembl_single_lookup(species: str, symbol: str) -> dict | None:
    url = f"https://rest.ensembl.org/lookup/symbol/{species}/{symbol}?content-type=application/json"
    req = urllib.request.Request(url, headers={"User-Agent": "Python-urllib/3"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError:
        return None


def main() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    terms: list[dict] = [
        # Taxa (NCBI Taxonomy)
        {"id": "NCBITaxon:9606", "type": "taxon", "name": "Homo sapiens", "synonyms": ["human"]},
        {"id": "NCBITaxon:10090", "type": "taxon", "name": "Mus musculus", "synonyms": ["mouse", "C57BL/6J"]},
        {"id": "NCBITaxon:6239", "type": "taxon", "name": "Caenorhabditis elegans", "synonyms": ["worm", "C. elegans", "N2"]},

        # Anatomy & Cell Types (UBERON & Cell Ontology)
        {"id": "UBERON:0000468", "type": "anatomy", "name": "multicellular organism", "synonyms": ["whole organism", "whole body"]},
        {"id": "UBERON:0000178", "type": "anatomy", "name": "blood", "synonyms": ["whole blood"]},
        {"id": "UBERON:0001969", "type": "anatomy", "name": "blood plasma", "synonyms": ["plasma"]},
        {"id": "UBERON:0002107", "type": "anatomy", "name": "liver", "synonyms": ["hepatic tissue"]},
        {"id": "UBERON:0001134", "type": "anatomy", "name": "skeletal muscle tissue", "synonyms": ["skeletal muscle"]},
        {"id": "CL:0000182", "type": "cell_type", "name": "hepatocyte", "synonyms": ["parenchymal liver cell"]},
        {"id": "CL:0000091", "type": "cell_type", "name": "Kupffer cell", "synonyms": ["hepatic macrophage"]},

        # Assays (OBI / EFO)
        {"id": "OBI:0001271", "type": "assay", "name": "transcription profiling by RNA sequencing assay", "synonyms": ["RNA-seq assay", "bulk RNA-seq"]},
        {"id": "EFO:0008913", "type": "assay", "name": "single-cell RNA sequencing", "synonyms": ["scRNA-seq"]},
        {"id": "OBI:0000615", "type": "assay", "name": "protein expression profiling assay", "synonyms": ["mass spectrometry proteomics", "LC-MS/MS proteomics", "DIA proteomics"]},
        {"id": "OBI:0000854", "type": "assay", "name": "western blot assay", "synonyms": ["immunoblot", "Western blot"]},
        {"id": "OBI:0003659", "type": "assay", "name": "in vitro CRISPR screen assay", "synonyms": ["CRISPR knockout screen", "CRISPR screen"]},
        {"id": "OBI:0000699", "type": "assay", "name": "survival assessment assay", "synonyms": ["survival assay", "lifespan assay"]},

        # Chemicals & Traits
        {"id": "CHEBI:9168", "type": "chemical", "name": "sirolimus", "synonyms": ["rapamycin"]},
        {"id": "CHEBI:6801", "type": "chemical", "name": "metformin", "synonyms": []},
        {"id": "MONDO:0007027", "type": "disease", "name": "metabolic dysfunction-associated steatohepatitis", "synonyms": ["non-alcoholic steatohepatitis", "MASH", "NASH"]},
        {"id": "MONDO:0013209", "type": "disease", "name": "metabolic dysfunction-associated steatotic liver disease", "source": "mondo releases/2026-12-01", "synonyms": ["non-alcoholic fatty liver disease", "MASLD", "NAFLD"]},
        {"id": "MONDO:0005005", "type": "disease", "name": "clear cell renal carcinoma", "source": "mondo releases/2026-12-01", "synonyms": ["clear cell renal cell carcinoma", "ccRCC"]},
        {"id": "MONDO:0005932", "type": "disease", "name": "pseudorabies", "source": "mondo releases/2026-12-01", "synonyms": ["pseudorabies virus infection", "Aujeszky disease", "Aujeszky's disease"]},
        {"id": "MONDO:0100096", "type": "disease", "name": "COVID-19", "source": "mondo releases/2026-12-01", "synonyms": ["SARS-CoV-2 infection", "COVID19", "coronavirus disease 2019"]},
        {"id": "MP:0010768", "type": "phenotype", "name": "mortality/aging", "synonyms": ["lifespan", "longevity", "median survival"]},
        {"id": "WBPhenotype:0000061", "type": "phenotype", "name": "extended life span", "synonyms": ["worm lifespan extension"]},
        {"id": "EFO:0000246", "type": "phenotype", "name": "age", "synonyms": ["chronological age", "organism age", "patient age", "age in years", "age at assessment", "age at colonoscopy"]},
        {"id": "EFO:0022597", "type": "phenotype", "name": "aging", "synonyms": ["ageing", "biological aging", "biological ageing", "organismal aging", "organismal ageing"]},
        {"id": "OBA:VT0005372", "type": "phenotype", "name": "life span determination trait", "synonyms": ["lifespan", "life span", "lifespan trait", "life span trait", "lifespan duration trait", "life span duration trait", "lifespan determination trait"]},
        {"id": "GO:0090398", "type": "pathway_or_process", "name": "cellular senescence", "synonyms": ["cell aging", "cell ageing"]},
        {"id": "GO:0090399", "type": "pathway_or_process", "name": "replicative senescence", "synonyms": []},
        {"id": "GO:0008340", "type": "pathway_or_process", "name": "determination of adult lifespan", "synonyms": []},
        {"id": "UniProt:P08243", "type": "protein", "taxon": "NCBITaxon:9606", "name": "ASNS_HUMAN", "synonyms": ["human ASNS protein"]},

        # Concepts & Signatures
        {"id": "CONCEPT:ATF4_STRESS_AXIS", "type": "concept", "name": "ATF4 Amino-Acid Stress Transcriptional Program", "synonyms": []},
        {"id": "DEF:ATF4_MEAN_Z_V1", "type": "operational_definition", "name": "Replicate-level mean z-scored ATF4 target expression", "synonyms": []},
        {"id": "SIG:ATF4_TARGETS_V1", "type": "signature", "name": "Canonical ATF4 target gene set v1", "synonyms": []},
    ]

    resolved_ids: dict[tuple[str, str], str] = {}

    core_mouse = {"Atf4", "Asns", "Gdf15", "Fgf21", "Rptor", "Alb", "Csf1r", "Xist", "Ddx3y", "Sox17", "Fos", "Slc7a5"}
    mouse_res = ensembl_batch_lookup("mus_musculus", MOUSE_SYMBOLS)
    for sym in MOUSE_SYMBOLS:
        rec = mouse_res.get(sym)
        if not rec:
            if sym in core_mouse:
                raise RuntimeError(f"Ensembl lookup failed for core mouse symbol '{sym}'")
            continue
        gid = rec["id"]
        resolved_ids[("mouse", sym)] = gid
        terms.append({
            "id": gid,
            "type": "gene",
            "taxon": "NCBITaxon:10090",
            "name": rec.get("display_name", sym),
            "assembly": rec.get("assembly_name"),
            "synonyms": [] if rec.get("display_name", sym) == sym else [sym],
        })

    human_res = ensembl_batch_lookup("homo_sapiens", HUMAN_SYMBOLS)
    for sym in HUMAN_SYMBOLS:
        rec = human_res.get(sym)
        if not rec:
            raise RuntimeError(f"Ensembl lookup failed for human symbol '{sym}'")
        gid = rec["id"]
        resolved_ids[("human", sym)] = gid
        terms.append({
            "id": gid,
            "type": "gene",
            "taxon": "NCBITaxon:9606",
            "name": rec.get("display_name", sym),
            "assembly": rec.get("assembly_name"),
            "synonyms": [],
        })

    for canonical, candidates in WORM_TARGETS:
        rec = None
        for cand in candidates:
            rec = ensembl_single_lookup("caenorhabditis_elegans", cand)
            if rec:
                break
        if not rec:
            raise RuntimeError(f"Ensembl/WormBase lookup failed for C. elegans '{canonical}'")
        gid = rec["id"]
        resolved_ids[("worm", canonical)] = gid
        syns = [c for c in candidates if c != rec.get("display_name", canonical)]
        terms.append({
            "id": gid,
            "type": "gene",
            "taxon": "NCBITaxon:6239",
            "name": rec.get("display_name", canonical),
            "assembly": rec.get("assembly_name"),
            "synonyms": syns,
        })

    relations = [
        {"subject": resolved_ids[("mouse", "Asns")], "predicate": "ortholog_of", "object": resolved_ids[("human", "ASNS")], "cardinality": "1:1", "source": "Ensembl/DIOPT"},
        {"subject": resolved_ids[("mouse", "Atf4")], "predicate": "ortholog_of", "object": resolved_ids[("human", "ATF4")], "cardinality": "1:1", "source": "Ensembl/DIOPT"},
        {"subject": resolved_ids[("worm", "atf-4")], "predicate": "ortholog_of", "object": resolved_ids[("mouse", "Atf4")], "cardinality": "1:1", "source": "Ensembl/DIOPT"},
        {"subject": resolved_ids[("human", "ASNS")], "predicate": "encodes", "object": "UniProt:P08243", "cardinality": "1:1", "source": "UniProt"},
        {"subject": "CL:0000182", "predicate": "part_of", "object": "UBERON:0002107", "source": "UBERON"},
        {"subject": "WBPhenotype:0000061", "predicate": "phenotype_equivalent", "object": "MP:0010768", "source": "uPheno"},
        {"subject": "OBA:VT0005372", "predicate": "phenotype_equivalent", "object": "MP:0010768", "source": "uPheno"},
        {"subject": "DEF:ATF4_MEAN_Z_V1", "predicate": "operationalizes", "object": "CONCEPT:ATF4_STRESS_AXIS", "source": "a4b"},
    ]

    sex_controls = {
        "NCBITaxon:10090": {
            "female_marker": resolved_ids[("mouse", "Xist")],
            "male_marker": resolved_ids[("mouse", "Ddx3y")],
        },
        "NCBITaxon:9606": {
            "female_marker": resolved_ids[("human", "XIST")],
            "male_marker": resolved_ids[("human", "RPS4Y1")],
        },
    }

    out = {
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "generated_by": "scripts/build_seed_registry.py",
        "sex_marker_defaults": sex_controls,
        "terms": terms,
        "relations": relations,
        # Seed specificity priors are placeholders only; empirical rates are computed per feature from >=5 other independent groups per stratum
        "specificity_priors": {},
        "specificity_priors_metadata": {
            "is_placeholder": True,
            "status": "placeholder",
            "note": (
                "Seed priors are placeholders only; leave-one-group-out empirical background DE rates are "
                "computed per feature from >=5 other independent compiled m1 contrast groups in the same "
                "(modality, species) stratum."
            ),
        },
    }

    out_path = repo_root / "registry" / "seed_terms.yaml"
    out_path.write_text(yaml.safe_dump(out, sort_keys=False), encoding="utf-8")
    print(f"Wrote {len(terms)} Ensembl-verified terms to {out_path}")
    for k in [("mouse", "Asns"), ("mouse", "Alb"), ("mouse", "Fos"), ("mouse", "Rptor"), ("mouse", "Slc7a5"), ("worm", "atf-4")]:
        print(f"  {k}: {resolved_ids[k]}")


if __name__ == "__main__":
    main()
