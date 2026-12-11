"""KAN-273 Phase 2: ontology/ID crosswalks, Jensen COMPARTMENTS/TISSUES, GWAS Catalog, GTEx v10, and release verification.

100% offline tests (socket.connect blocked).
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import build_backbone_gtex_eqtl as bbgtex  # noqa: E402
import build_backbone_gwas_catalog as bbgwas  # noqa: E402
import build_backbone_jensen_compartments as bbjc  # noqa: E402
import build_backbone_jensen_tissues as bbjt  # noqa: E402
import build_backbone_release as bbrel  # noqa: E402
import verify_backbone_import as vbi  # noqa: E402
from a4b._common import USER_AGENT, load_backbone_sources  # noqa: E402
from a4b.backbone_crosswalks import (  # noqa: E402
    BtoCrosswalk,
    EnspGeneResolver,
    GoOntology,
    GtexTissueMapper,
)
from a4b.backbone_goa import UniProtGeneResolver, build_goa_tables  # noqa: E402
from a4b.backbone_gtex import build_gtex_eqtl_tables, check_gtex_source_file  # noqa: E402
from a4b.backbone_gwas import build_gwas_catalog_tables, normalise_gwas_trait_uris  # noqa: E402
from a4b.backbone_jensen import (  # noqa: E402
    build_jensen_compartments_tables,
    build_jensen_tissues_tables,
)
from a4b.backbone_pins import download_pinned_https, load_source_pin  # noqa: E402
from a4b.backbone_release import build_backbone_release  # noqa: E402
from a4b.imports import BACKBONE_SCHEMAS, read_backbone_table, validate_backbone_table  # noqa: E402

VERIFIER_SCRIPT = REPO_ROOT / "scripts" / "verify_backbone_import.py"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: Any) -> Any:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


def _resign_release(rel_dir: Path) -> None:
    manifest = json.loads((rel_dir / "manifest.json").read_text(encoding="utf-8"))
    for fname in manifest["files"]:
        manifest["sha256"][fname] = hashlib.sha256((rel_dir / fname).read_bytes()).hexdigest()
    (rel_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def _write_sample_go_obo(path: Path, *, compress: bool = False) -> Path:
    text = """format-version: 1.2
data-version: releases/2026-07-26

[Term]
id: GO:0005575
name: cellular_component
namespace: cellular_component

[Term]
id: GO:0005622
name: intracellular anatomical structure
namespace: cellular_component
is_a: GO:0005575 ! cellular_component

[Term]
id: GO:0005737
name: cytoplasm
namespace: cellular_component
alt_id: GO:0005999
is_a: GO:0005622 ! intracellular anatomical structure

[Term]
id: GO:0005634
name: nucleus
namespace: cellular_component
is_a: GO:0005622 ! intracellular anatomical structure

[Term]
id: GO:0005764
name: lysosome
namespace: cellular_component
relationship: part_of GO:0005737 ! cytoplasm

[Term]
id: GO:0099901
name: old cytoplasm term
namespace: cellular_component
is_obsolete: true
replaced_by: GO:0005737

[Term]
id: GO:0099902
name: dead term without replacement
namespace: cellular_component
is_obsolete: true
"""
    if compress:
        with gzip.open(path, "wb") as gz:
            gz.write(text.encode("utf-8"))
    else:
        path.write_text(text, encoding="utf-8")
    return path


def _write_sample_bto_and_targets(tmp_path: Path) -> tuple[Path, Path, Path]:
    bto_obo = tmp_path / "bto.obo"
    bto_obo.write_text(
        """format-version: 1.2
data-version: 2026-01-01

[Term]
id: BTO:0000000
name: BrendaTissueOBO

[Term]
id: BTO:0000759
name: liver
alt_id: BTO:0009759

[Term]
id: BTO:0000575
name: hepatocyte

[Term]
id: BTO:0000999
name: direct xreffed organ
xref: UBERON:0002048

[Term]
id: BTO:0000888
name: ambiguous tissue

[Term]
id: BTO:0000777
name: unmapped obscure tissue

[Term]
id: BTO:0009001
name: obsolete liver
is_obsolete: true
replaced_by: BTO:0000759

[Term]
id: BTO:0009002
name: obsolete unreplaced
is_obsolete: true
""",
        encoding="utf-8",
    )
    uberon_obo = tmp_path / "uberon-basic.obo"
    uberon_obo.write_text(
        """format-version: 1.2

[Term]
id: UBERON:0002107
name: liver
xref: BTO:0000759

[Term]
id: UBERON:0000956
name: cerebral cortex
xref: BTO:0000888

[Term]
id: UBERON:0002037
name: cerebellum
xref: BTO:0000888
""",
        encoding="utf-8",
    )
    cl_obo = tmp_path / "cl-basic.obo"
    cl_obo.write_text(
        """format-version: 1.2

[Term]
id: CL:0000182
name: hepatocyte
xref: BTO:0000575
""",
        encoding="utf-8",
    )
    return bto_obo, uberon_obo, cl_obo


def _write_sample_ensp_sources(tmp_path: Path) -> tuple[Path, Path, Path]:
    ensp_tsv = tmp_path / "ensp_map.tsv"
    ensp_tsv.write_text(
        "ensp_id\tensg_id\tsymbol\n"
        "ENSP00000219476\tENSG00000103197\tTSC2\n"
        "ENSP00000298552\tENSG00000165699\tTSC1\n"
        "ENSP00000354558\tENSG00000198793\tMTOR\n"
        "ENSP00000999001\tENSG00000216649\tGAGE12E\n"
        "ENSP00000999001\tENSG00000227488\tGAGE12D\n",
        encoding="utf-8",
    )

    gtf_gz = tmp_path / "human.gtf.gz"
    gtf_lines = [
        '16\thavana\tCDS\t100\t200\t.\t+\t0\tgene_id "ENSG00000103197.10"; gene_name "TSC2"; protein_id "ENSP00000219476.3";',
        '9\thavana\tCDS\t100\t200\t.\t+\t0\tgene_id "ENSG00000165699.5"; gene_name "TSC1"; protein_id "ENSP00000298552.2";',
        '1\thavana\tCDS\t100\t200\t.\t+\t0\tgene_id "ENSG00000198793.8"; gene_name "MTOR"; protein_id "ENSP00000354558.1";',
    ]
    with gzip.open(gtf_gz, "wb") as gz:
        gz.write(("\n".join(gtf_lines) + "\n").encode("utf-8"))

    db_path = tmp_path / "ensp_registry.sqlite"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE terms (seq INTEGER PRIMARY KEY, id TEXT UNIQUE, type TEXT, taxon TEXT, record TEXT);
        CREATE TABLE keys (key TEXT, seq INTEGER, rank INTEGER);
        """
    )
    conn.executemany(
        "INSERT INTO terms VALUES (?,?,?,?,?)",
        [
            (0, "ENSG00000103197", "gene", "NCBITaxon:9606", json.dumps({"id": "ENSG00000103197", "name": "TSC2"})),
            (1, "ENSG00000165699", "gene", "NCBITaxon:9606", json.dumps({"id": "ENSG00000165699", "name": "TSC1"})),
            (2, "ENSG00000198793", "gene", "NCBITaxon:9606", json.dumps({"id": "ENSG00000198793", "name": "MTOR"})),
        ],
    )
    conn.executemany(
        "INSERT INTO keys VALUES (?,?,?)",
        [
            ("ensp:ENSP00000219476", 0, 1),
            ("uniprot:p49815", 0, 1),
            ("ensp:ENSP00000298552", 1, 1),
            ("ensp:ENSP00000354558", 2, 1),
        ],
    )
    conn.commit()
    conn.close()
    return ensp_tsv, gtf_gz, db_path


def test_go_ontology_parser_alt_id_obsolete_ancestors_and_bounds(tmp_path: Path) -> None:
    obo_gz = _write_sample_go_obo(tmp_path / "go-basic.obo.gz", compress=True)
    go = GoOntology.from_obo(obo_gz)
    assert go.data_version == "releases/2026-07-26"
    assert go.resolve_id("GO:0005737") == ("GO:0005737", None)
    assert go.resolve_id("GO:0005999") == ("GO:0005737", None)
    assert go.resolve_id("GO:0099901") == ("GO:0005737", None)
    assert go.term_name("GO:0005999") == "cytoplasm"
    assert go.term_aspect("GO:0005737") == "C"

    # Root and unreplaced obsolete refused cleanly
    assert go.resolve_id("GO:0005575")[0] is None
    assert "root" in (go.resolve_id("GO:0005575")[1] or "")
    assert go.resolve_id("GO:0099902")[0] is None
    assert "obsolete" in (go.resolve_id("GO:0099902")[1] or "")
    assert go.resolve_id("GO:1234567")[0] is None

    # Ancestor closure across is_a and part_of
    assert go.ancestors("GO:0005764", include_part_of=True) == frozenset({"GO:0005737", "GO:0005622", "GO:0005575"})
    assert go.ancestors("GO:0005764", include_part_of=False) == frozenset()
    assert go.is_descendant_of("GO:0005764", "GO:0005622") is True

    # Symlink, FIFO, and size bound refusal
    sym = tmp_path / "sym.obo.gz"
    sym.symlink_to(obo_gz)
    with pytest.raises(ValueError, match="symlink"):
        GoOntology.from_obo(sym)

    fifo = tmp_path / "pipe.obo"
    os.mkfifo(fifo)
    with pytest.raises(ValueError, match="not a regular file"):
        GoOntology.from_obo(fifo)

    with pytest.raises(ValueError, match="maximum size"):
        GoOntology.from_obo(obo_gz, max_bytes=16)


def test_bto_crosswalk_and_ensp_resolver_determinism_and_hostile_probes(tmp_path: Path) -> None:
    bto_obo, uberon_obo, cl_obo = _write_sample_bto_and_targets(tmp_path)
    cw = BtoCrosswalk.from_files(bto_obo=bto_obo, uberon_obo=uberon_obo, cl_obo=cl_obo)

    # Root BTO:0000000 always excluded
    assert cw.resolve("BTO:0000000") is None
    assert "root" in cw.explain_unmapped("BTO:0000000")

    # alt_id and replaced_by resolve to UBERON:0002107
    m_liver = cw.resolve("BTO:0000759")
    assert m_liver is not None and m_liver.target_id == "UBERON:0002107" and m_liver.target_type == "tissue"
    assert cw.resolve("BTO:0009759").target_id == "UBERON:0002107"  # type: ignore[union-attr]
    assert cw.resolve("BTO:0009001").target_id == "UBERON:0002107"  # type: ignore[union-attr]

    # CL mapping
    m_hep = cw.resolve("BTO:0000575")
    assert m_hep is not None and m_hep.target_id == "CL:0000182" and m_hep.target_type == "cell_type"

    # Direct BTO xref
    m_lung = cw.resolve("BTO:0000999")
    assert m_lung is not None and m_lung.target_id == "UBERON:0002048"

    # Ambiguous and unmapped BTOs never silently guessed
    assert cw.resolve("BTO:0000888") is None
    assert "ambiguous" in cw.explain_unmapped("BTO:0000888")
    assert cw.resolve("BTO:0000777") is None
    assert "unmapped" in cw.explain_unmapped("BTO:0000777")
    assert cw.resolve("BTO:0009002") is None
    assert "obsolete" in cw.explain_unmapped("BTO:0009002")

    # Roundtrip TSV persistence
    cw_tsv = cw.to_tsv(tmp_path / "bto_crosswalk.tsv")
    cw2 = BtoCrosswalk.from_tsv(cw_tsv)
    assert cw2.resolve("BTO:0000759").target_id == "UBERON:0002107"  # type: ignore[union-attr]

    # ENSP -> ENSG from TSV, GTF.gz, and SQLite (including `?` path)
    ensp_tsv, gtf_gz, db_path = _write_sample_ensp_sources(tmp_path)
    r_tsv = EnspGeneResolver.from_tsv(ensp_tsv)
    assert r_tsv.resolve_ensp("ENSP00000219476") == ("ENSG00000103197", "TSC2")
    assert r_tsv.resolve_ensp("9606.ENSP00000219476.3") == ("ENSG00000103197", "TSC2")
    assert r_tsv.resolve_ensp("ENSP00000999001") is None and r_tsv.is_ambiguous("ENSP00000999001")

    r_gtf = EnspGeneResolver.from_gtf(gtf_gz)
    assert r_gtf.resolve_ensp("ENSP00000298552") == ("ENSG00000165699", "TSC1")

    q_db = tmp_path / "q?db.sqlite"
    shutil.copy(db_path, q_db)
    r_sql = EnspGeneResolver.from_sqlite(q_db)
    assert r_sql.resolve_ensp("ENSP00000354558") == ("ENSG00000198793", "MTOR")


def test_jensen_compartments_importer_filters_dedup_and_adversarial_probes(tmp_path: Path) -> None:
    ensp_tsv, _, _ = _write_sample_ensp_sources(tmp_path)
    go_obo = _write_sample_go_obo(tmp_path / "go-basic.obo")

    know_tsv = tmp_path / "human_compartment_knowledge_full.tsv"
    know_tsv.write_text(
        "\n".join([
            "ENSP00000219476\tTSC2\tGO:0005737\tcytoplasm\tUniProtKB-KW\tIDA\t4.5",
            "ENSP00000219476\tTSC2\tGO:0005999\tcytoplasm\tUniProtKB-KW\tTAS\t3.5",  # alt_id -> GO:0005737 dedup
            "ENSP00000298552\tTSC1\tGO:0099901\told cyto\tUniProtKB\tIC\t4.0",  # replaced_by -> GO:0005737
            # Excluded rows:
            "ENSP00000219476\tTSC2\tGO:0005634\tnucleus\tUniProtKB-KW\tIEA\t5.0",  # IEA
            "ENSP00000219476\tTSC2\tGO:0005737\tcytoplasm\tUniProtKB\tISS\t4.5",  # ISS outside GO_OPEN_CORE_CODES
            "ENSP00000219476\tTSC2\tGO:0005737\tcytoplasm\tUniProtKB\tIBA\t4.5",  # IBA excluded
            "ENSP00000219476\tTSC2\tGO:0005737\tcytoplasm\t5.21\t2.605\t4.0",  # textmining-shaped numeric row
            "ENSP00000219476\tTSC2\tGO:0005575\tcellular_component\tUniProtKB\tIDA\t5.0",  # root
            "ENSP00000219476\tTSC2\tGO:0005764\tlysosome\tUniProtKB\tTAS\t2.0",  # low score
            "ENSP00000219476\tTSC2\tGO:0099902\tdead\tUniProtKB\tTAS\t4.0",  # obsolete unreplaced
            "ENSP00000999001\tGAGE12E\tGO:0005634\tnucleus\tUniProtKB\tIDA\t4.0",  # ambiguous ENSP
            "ENSP00000000000\tMISSING\tGO:0005634\tnucleus\tUniProtKB\tIDA\t4.0",  # unresolved ENSP
        ]) + "\n",
        encoding="utf-8",
    )
    exp_tsv = tmp_path / "human_compartment_experiments_full.tsv"
    exp_tsv.write_text(
        "\n".join([
            "ENSP00000354558\tMTOR\tGO:0005764\tlysosome\tHPA\tMain location\t4.2",
            "ENSP00000354558\tMTOR\tGO:0005737\tcytoplasm\tHPA\tUncertain\t1.0",  # < 2.0 default excluded
            "ENSP00000354558\tMTOR\tGO:0005575\tcellular_component\tHPA\tMain location\t4.2",  # root with go_obo
            "ENSP00000298552\tTSC1\tGO:0005634\tnucleus\tOtherDB\tHigh\t4.0",  # non-HPA excluded
        ]) + "\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "jc_out"
    summary = build_jensen_compartments_tables(
        out_dir,
        upstream_release="jensen_compartments@2026-11-27",
        knowledge_tsv=know_tsv,
        experiments_tsv=exp_tsv,
        ensp_tsv=ensp_tsv,
        go_obo=go_obo,
    )
    assert summary["rows"]["backbone_assertions"] == 3
    rows = read_backbone_table(out_dir / "assertions.parquet", "backbone_assertions").to_pylist()
    assert {r["evidence_channel"] for r in rows} == {"curated_knowledge"}
    assert all(r["object_id"] != "GO:0005575" and r["evidence_type"] != "IEA" for r in rows)
    tsc2 = next(r for r in rows if r["subject_id"] == "ENSG00000103197")
    assert tsc2["score"] == pytest.approx(4.5)  # higher-scoring IDA kept over TAS alt_id

    excl = {r["reason"]: int(r["count"]) for r in csv.DictReader((out_dir / "exclusions.csv").open())}
    assert excl["excluded electronic_iea (IEA) in Jensen knowledge"] == 1
    assert excl["excluded disallowed evidence code 'ISS' in Jensen knowledge"] == 1
    assert excl["excluded phylogenetic_iba (IBA) in Jensen knowledge"] == 1
    assert excl["excluded disallowed evidence code '2.605' in Jensen knowledge"] == 1
    assert excl["uninformative root ontology term GO:0005575"] == 2
    assert excl["Jensen knowledge confidence below 3.0"] == 1
    assert excl["Jensen experiment confidence below 2.0"] == 1
    assert excl["obsolete GO term without unique replacement (GO:0099902)"] == 1
    assert excl["ambiguous ENSP protein ID (maps to multiple human Ensembl genes)"] == 1
    assert excl["unresolved ENSP protein ID"] == 1
    assert excl["excluded non-HPA compartment experiment source 'OtherDB'"] == 1
    assert excl["duplicate (subject_id, object_id, relationship_source, original_source) collapsed"] == 1

    # Hostile filename / symlink / line-length / CLI pin probes
    for bad_name in (
        "human_compartment_textmining_full.tsv",
        "human_compartment_integrated_full.tsv",
        "human_compartment_predictions_full.tsv",
    ):
        bad_p = tmp_path / bad_name
        bad_p.write_text("x\n", encoding="utf-8")
        with pytest.raises(ValueError, match="forbidden backbone filename"):
            build_jensen_compartments_tables(
                tmp_path / f"bad_{bad_name}",
                upstream_release="jensen_compartments@2026-11-27",
                knowledge_tsv=bad_p,
                ensp_tsv=ensp_tsv,
            )

    sym_p = tmp_path / "sym_comp.tsv"
    sym_p.symlink_to(know_tsv)
    with pytest.raises(ValueError, match="symlink"):
        build_jensen_compartments_tables(
            tmp_path / "bad_sym",
            upstream_release="jensen_compartments@2026-11-27",
            knowledge_tsv=sym_p,
            ensp_tsv=ensp_tsv,
        )

    with pytest.raises(ValueError, match="maximum length"):
        build_jensen_compartments_tables(
            tmp_path / "bad_line",
            upstream_release="jensen_compartments@2026-11-27",
            knowledge_tsv=know_tsv,
            ensp_tsv=ensp_tsv,
            max_line_bytes=20,
        )

    assert bbjc.main([
        "--knowledge-tsv", str(know_tsv),
        "--out-dir", str(tmp_path / "jc_cli_unpinned"),
        "--ensp-tsv", str(ensp_tsv),
        "--upstream-release", "jensen_compartments@2026-11-27",
    ]) == 1
    k_sha = hashlib.sha256(know_tsv.read_bytes()).hexdigest()
    assert bbjc.main([
        "--knowledge-tsv", str(know_tsv),
        "--out-dir", str(tmp_path / "jc_cli_ok"),
        "--ensp-tsv", str(ensp_tsv),
        "--go-obo", str(go_obo),
        "--upstream-release", "jensen_compartments@2026-11-27",
        "--expected-knowledge-sha256", k_sha,
    ]) == 0


def test_jensen_tissues_importer_enforces_hpa_rnaseq_allowlist_and_bto_crosswalk(tmp_path: Path) -> None:
    ensp_tsv, _, _ = _write_sample_ensp_sources(tmp_path)
    bto_obo, uberon_obo, cl_obo = _write_sample_bto_and_targets(tmp_path)

    know_tsv = tmp_path / "human_tissue_knowledge_full.tsv"
    know_tsv.write_text(
        "\n".join([
            "ENSP00000219476\tTSC2\tBTO:0000759\tliver\tUniProtKB\tCURATED\t4.0",
            "ENSP00000298552\tTSC1\tBTO:0000575\thepatocyte\tUniProtKB\tCURATED\t4.1",
            "ENSP00000219476\tTSC2\tBTO:0000000\troot\tUniProtKB\tCURATED\t5.0",  # root excluded
            "ENSP00000219476\tTSC2\tBTO:0000759\tliver\tUniProtKB\tIEA\t5.0",  # IEA excluded
            "ENSP00000219476\tTSC2\tBTO:0000777\tunknown\tUniProtKB\tCURATED\t4.5",  # unmapped BTO
            "ENSP00000219476\tTSC2\tBTO:0000888\tambig\tUniProtKB\tCURATED\t4.5",  # ambiguous BTO
        ]) + "\n",
        encoding="utf-8",
    )

    exp_tsv = tmp_path / "human_tissue_experiments_full.tsv"
    exp_tsv.write_text(
        "\n".join([
            "ENSP00000219476\tTSC2\tBTO:0000759\tliver\tHPA\tHigh\t4.0",
            "ENSP00000298552\tTSC1\tBTO:0000575\thepatocyte\tHPA-RNA\t12.5 NX\t3.8",
            "ENSP00000354558\tMTOR\tBTO:0000999\tlung\tRNA-seq\t18.2 TPM\t4.4",
            # Legacy sources explicitly excluded and counted
            "ENSP00000219476\tTSC2\tBTO:0000759\tliver\tGNF\t100\t4.0",
            "ENSP00000219476\tTSC2\tBTO:0000759\tliver\tHPM\t10\t4.0",
            "ENSP00000219476\tTSC2\tBTO:0000759\tliver\tExon array\t5\t4.0",
            "ENSP00000219476\tTSC2\tBTO:0000759\tliver\tCardiac proteome\t3\t4.0",
            "ENSP00000219476\tTSC2\tBTO:0000759\tliver\tUniGene\t2\t4.0",
            "ENSP00000219476\tTSC2\tBTO:0000000\troot\tHPA\tHigh\t5.0",
        ]) + "\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "jt_out"
    summary = build_jensen_tissues_tables(
        out_dir,
        upstream_release="jensen_tissues@2026-11-27",
        knowledge_tsv=know_tsv,
        experiments_tsv=exp_tsv,
        ensp_tsv=ensp_tsv,
        bto_obo=bto_obo,
        uberon_obo=uberon_obo,
        cl_obo=cl_obo,
    )
    assert summary["rows"]["backbone_assertions"] == 2
    assert summary["rows"]["backbone_levels"] == 3

    a_rows = read_backbone_table(out_dir / "assertions.parquet", "backbone_assertions").to_pylist()
    assert {r["object_id"] for r in a_rows} == {"UBERON:0002107", "CL:0000182"}
    assert {r["evidence_channel"] for r in a_rows} == {"baseline_expression"}

    l_rows = read_backbone_table(out_dir / "levels.parquet", "backbone_levels").to_pylist()
    assert {r["datatype_id"] for r in l_rows} == {"HPA", "HPA-RNA", "RNA-seq"}
    hep_lvl = next(r for r in l_rows if r["cell_type_id"] == "CL:0000182")
    assert hep_lvl["value"] == pytest.approx(12.5) and hep_lvl["unit"] == "NX"

    excl_rows = list(csv.DictReader((out_dir / "exclusions.csv").open()))
    excl_map = {(r["table"], r["reason"]): int(r["count"]) for r in excl_rows}
    for legacy in ("GNF", "HPM", "Exon array", "Cardiac proteome", "UniGene"):
        assert excl_map[("backbone_levels", f"excluded legacy/unlisted tissue experiment source {legacy!r}")] == 1
    assert excl_map[("backbone_assertions", "unmapped BTO term (no UBERON/CL crosswalk)")] == 1
    assert excl_map[("backbone_assertions", "ambiguous BTO->UBERON/CL crosswalk (maps to multiple terms)")] == 1
    assert excl_map[("backbone_assertions", "uninformative root ontology term BTO:0000000")] == 1
    assert excl_map[("backbone_levels", "uninformative root ontology term BTO:0000000")] == 1

    # Forbidden textmining/integrated filenames refused
    bad_tm = tmp_path / "human_tissue_textmining_full.tsv"
    bad_tm.write_text("x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="forbidden backbone filename"):
        build_jensen_tissues_tables(
            tmp_path / "jt_tm",
            upstream_release="jensen_tissues@2026-11-27",
            experiments_tsv=bad_tm,
            ensp_tsv=ensp_tsv,
            bto_obo=bto_obo,
            uberon_obo=uberon_obo,
        )

    # CLI pin test
    assert bbjt.main([
        "--knowledge-tsv", str(know_tsv),
        "--out-dir", str(tmp_path / "jt_cli_unpinned"),
        "--ensp-tsv", str(ensp_tsv),
        "--bto-obo", str(bto_obo),
        "--uberon-obo", str(uberon_obo),
        "--upstream-release", "jensen_tissues@2026-11-27",
    ]) == 1
    k_sha = hashlib.sha256(know_tsv.read_bytes()).hexdigest()
    e_sha = hashlib.sha256(exp_tsv.read_bytes()).hexdigest()
    assert bbjt.main([
        "--knowledge-tsv", str(know_tsv),
        "--experiments-tsv", str(exp_tsv),
        "--out-dir", str(tmp_path / "jt_cli_ok"),
        "--ensp-tsv", str(ensp_tsv),
        "--bto-obo", str(bto_obo),
        "--uberon-obo", str(uberon_obo),
        "--cl-obo", str(cl_obo),
        "--upstream-release", "jensen_tissues@2026-11-27",
        "--expected-knowledge-sha256", k_sha,
        "--expected-experiments-sha256", e_sha,
    ]) == 0


def test_gwas_catalog_importer_trait_normalisation_pvalues_and_exclusions(tmp_path: Path) -> None:
    assert normalise_gwas_trait_uris(
        "http://www.ebi.ac.uk/efo/EFO_0000270, http://purl.obolibrary.org/obo/MONDO_0001734"
    ) == ["EFO:0000270", "MONDO:0001734"]

    header = [
        "DATE", "PUBMEDID", "DISEASE/TRAIT", "CHR_ID", "CHR_POS", "MAPPED_GENE",
        "SNP_GENE_IDS", "SNPS", "SNP_ID_CURRENT", "STRONGEST SNP-RISK ALLELE",
        "P-VALUE", "OR or BETA", "95% CI (TEXT)", "MAPPED_TRAIT", "MAPPED_TRAIT_URI", "STUDY ACCESSION",
    ]
    rows = [
        ["2025-01-10", "35000000", "tuberous sclerosis", "16", "2047981", "TSC2",
         "ENSG00000103197", "rs12345", "12345", "rs12345-A", "1.5E-12", "0.42", "[0.30-0.54]",
         "tuberous sclerosis", "http://purl.obolibrary.org/obo/MONDO_0001734", "GCST90001234"],
        ["2025-02-01", "35000001", "asthma", "9", "135772000", "TSC1",
         "ENSG00000165699", "rs67890", "67890", "rs67890-G", "2.0E-9", "1.35", "[1.20-1.50]",
         "asthma", "http://www.ebi.ac.uk/efo/EFO_0000270", "GCST90001235"],
        # Excluded rows:
        ["2025-02-01", "35000002", "bad study", "1", "100", "MTOR",
         "ENSG00000198793", "rs111", "111", "rs111-C", "1E-8", "0.2", "", "asthma",
         "http://www.ebi.ac.uk/efo/EFO_0000270", "INVALID_STUDY"],
        ["2025-02-01", "35000003", "bad pval", "1", "101", "MTOR",
         "ENSG00000198793", "rs112", "112", "rs112-C", "1.5", "0.2", "", "asthma",
         "http://www.ebi.ac.uk/efo/EFO_0000270", "GCST90001236"],
        ["2025-02-01", "35000004", "missing trait", "1", "102", "MTOR",
         "ENSG00000198793", "rs113", "113", "rs113-C", "1E-8", "0.2", "", "unknown",
         "", "GCST90001237"],
        ["2025-02-01", "35000005", "intergenic", "1", "103", "INTERGENIC",
         "", "rs114", "114", "rs114-C", "1E-8", "0.2", "", "asthma",
         "http://www.ebi.ac.uk/efo/EFO_0000270", "GCST90001238"],
    ]
    assoc_tsv = tmp_path / "gwas_assoc.tsv"
    assoc_tsv.write_text("\n".join(["\t".join(header), *("\t".join(r) for r in rows)]) + "\n", encoding="utf-8")

    studies_tsv = tmp_path / "gwas_studies.tsv"
    studies_tsv.write_text(
        "STUDY ACCESSION\tPUBMEDID\tDATE\tMAPPED_TRAIT\tMAPPED_TRAIT_URI\n"
        "GCST90001234\t35000000\t2025-01-10\ttuberous sclerosis\thttp://purl.obolibrary.org/obo/MONDO_0001734\n"
        "GCST90001235\t35000001\t2025-02-01\tasthma\thttp://www.ebi.ac.uk/efo/EFO_0000270\n"
        "GCST90001236\t35000003\t2025-02-01\tasthma\thttp://www.ebi.ac.uk/efo/EFO_0000270\n"
        "GCST90001237\t35000004\t2025-02-01\tunknown\t\n"
        "GCST90001238\t35000005\t2025-02-01\tasthma\thttp://www.ebi.ac.uk/efo/EFO_0000270\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "gwas_out"
    summary = build_gwas_catalog_tables(
        assoc_tsv, out_dir, upstream_release="gwas_catalog@2026-12-08", studies_tsv=studies_tsv
    )
    assert summary["rows"]["variant_assertions"] == 2
    assert summary["rows"]["backbone_assertions"] == 2

    vrows = read_backbone_table(out_dir / "variant_assertions.parquet", "variant_assertions").to_pylist()
    assert {r["object_id"] for r in vrows} == {"MONDO:0001734", "EFO:0000270"}
    assert {r["evidence_channel"] for r in vrows} == {"gwas_curated_top_hit"}
    assert all(r["publication_ids"][0].startswith("PMID:") for r in vrows)

    excl = {r["reason"]: int(r["count"]) for r in csv.DictReader((out_dir / "exclusions.csv").open())}
    assert excl["invalid or missing GCST study accession"] == 1
    assert excl["non-finite or out-of-range p-value"] == 1
    assert excl["missing or unparseable EFO/MONDO trait URI"] == 1
    assert excl["no mapped Ensembl gene ID"] == 1

    # CLI pin enforcement
    a_sha = hashlib.sha256(assoc_tsv.read_bytes()).hexdigest()
    assert bbgwas.main([
        "--associations-tsv", str(assoc_tsv),
        "--out-dir", str(tmp_path / "gwas_cli_unpinned"),
        "--upstream-release", "gwas_catalog@2026-12-08",
    ]) == 1
    assert bbgwas.main([
        "--associations-tsv", str(assoc_tsv),
        "--out-dir", str(tmp_path / "gwas_cli_ok"),
        "--upstream-release", "gwas_catalog@2026-12-08",
        "--expected-sha256", a_sha,
    ]) == 0


def test_gtex_v10_importer_uberon_mapping_and_dbgap_individual_refusals(tmp_path: Path) -> None:
    egenes_gz = tmp_path / "Brain_Cortex.v10.eGenes.txt.gz"
    eg_text = (
        "gene_id\tgene_name\tvariant_id\tpval_nominal\tslope\tpval_beta\tqval\n"
        "ENSG00000103197.10\tTSC2\tchr16_2047981_A_G_b38\t1.5e-12\t0.42\t1.0e-10\t1.0e-8\n"
        "ENSG00000165699.5\tTSC1\tchr9_135772000_G_A_b38\t2.0e-5\t-0.18\t0.25\t0.30\n"  # qval > 0.05 excluded
    )
    with gzip.open(egenes_gz, "wb") as gz:
        gz.write(eg_text.encode("utf-8"))

    pairs_tsv = tmp_path / "Whole_Blood.v10.signif_variant_gene_pairs.txt"
    pairs_tsv.write_text(
        "variant_id\tgene_id\tgene_name\trs_id\tpval_nominal\tslope\n"
        "chr1_11166592_C_T_b38\tENSG00000198793.8\tMTOR\trs123\t3.0e-11\t-0.31\n"
        "chr1_11166999_A_G_b38\tBAD_GENE\tBAD\trs124\t3.0e-11\t0.10\n",
        encoding="utf-8",
    )
    unmapped_tsv = tmp_path / "Mystery_Organ.v10.eGenes.txt"
    unmapped_tsv.write_text(
        "gene_id\tgene_name\tpval_nominal\tslope\tqval\n"
        "ENSG00000103197.1\tTSC2\t1e-8\t0.2\t1e-6\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "gtex_out"
    summary = build_gtex_eqtl_tables(
        out_dir,
        upstream_release="gtex_v10_eqtl@2024-11",
        egenes_files=[egenes_gz, unmapped_tsv],
        signif_pairs_files=[pairs_tsv],
    )
    assert summary["rows"]["backbone_assertions"] == 1
    assert summary["rows"]["variant_assertions"] == 2

    arows = read_backbone_table(out_dir / "assertions.parquet", "backbone_assertions").to_pylist()
    assert arows[0]["object_id"] == "UBERON:0000956" and arows[0]["tissue_id"] == "UBERON:0000956"
    assert arows[0]["evidence_channel"] == "cis_eqtl_summary"

    vrows = read_backbone_table(out_dir / "variant_assertions.parquet", "variant_assertions").to_pylist()
    assert {r["biosample_id"] for r in vrows} == {"UBERON:0000956", "UBERON:0000178"}

    excl = {r["reason"]: int(r["count"]) for r in csv.DictReader((out_dir / "exclusions.csv").open())}
    assert excl["eGene qval above 0.05"] == 1
    assert excl["unmapped GTEx tissue to UBERON/CL"] == 1
    assert excl["invalid or non-Ensembl gene_id"] == 1

    # Hostile dbGaP / individual-level genotype probes refused hard
    for bad_name in ("GTEx_dbGaP_phs000424.tsv", "GTEx_genotypes.vcf.gz", "individual_dosage.bed"):
        bp = tmp_path / bad_name
        bp.write_text("x\n", encoding="utf-8")
        with pytest.raises(ValueError, match="refused"):
            check_gtex_source_file(bp)

    bad_hdr = tmp_path / "Brain_Cortex.v10.eGenes.txt"
    bad_hdr.write_text(
        "gene_id\tpval_nominal\tslope\tqval\tSAMPID\n"
        "ENSG00000103197\t1e-8\t0.2\t1e-6\tGTEX-1117F-0226-SM-5GZZ7\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="dbGaP prohibited"):
        build_gtex_eqtl_tables(
            tmp_path / "gtex_bad_hdr", upstream_release="gtex_v10_eqtl@2024-11", egenes_files=[bad_hdr]
        )

    bad_geno_row = tmp_path / "Liver.v10.signif_variant_gene_pairs.txt"
    bad_geno_row.write_text(
        "variant_id\tgene_id\tpval_nominal\tslope\textra\n"
        "chr1_100_A_G\tENSG00000103197\t1e-8\t0.2\t0/1\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="genotype call"):
        build_gtex_eqtl_tables(
            tmp_path / "gtex_bad_geno", upstream_release="gtex_v10_eqtl@2024-11", signif_pairs_files=[bad_geno_row]
        )

    # CLI pin enforcement
    eg_sha = hashlib.sha256(egenes_gz.read_bytes()).hexdigest()
    assert bbgtex.main([
        "--egenes", str(egenes_gz),
        "--out-dir", str(tmp_path / "gtex_cli_unpinned"),
        "--upstream-release", "gtex_v10_eqtl@2024-11",
    ]) == 1
    assert bbgtex.main([
        "--egenes", str(egenes_gz),
        "--out-dir", str(tmp_path / "gtex_cli_ok"),
        "--upstream-release", "gtex_v10_eqtl@2024-11",
        "--expected-sha256", eg_sha,
    ]) == 0


def test_full_phase1_plus_phase2_release_verification_and_hostile_probes(tmp_path: Path) -> None:
    # Build all Phase 1 + Phase 2 direct sources and unify via build_backbone_release
    ensp_tsv, _, reg_db = _write_sample_ensp_sources(tmp_path)
    go_obo = _write_sample_go_obo(tmp_path / "go-basic.obo")
    bto_obo, uberon_obo, cl_obo = _write_sample_bto_and_targets(tmp_path)

    # 1. GOA (covers TSC2 -> GO:0005737 so COMPARTMENTS duplicate is suppressed)
    gaf_path = tmp_path / "goa_human.gaf.gz"
    gaf_content = "\n".join([
        "!gaf-version: 2.2",
        "!date-generated: 2026-05-21T08:10",
        "!go-version: releases/2026-04-27",
        "\t".join(["UniProtKB", "P49815", "TSC2", "located_in", "GO:0005737", "PMID:1001", "IDA", "", "C",
                   "TSC2", "", "protein", "taxon:9606", "20260501", "UniProt", "", ""]),
        "\t".join(["UniProtKB", "P49815", "TSC2", "enables", "GO:0005096", "PMID:2001", "IBA", "", "F",
                   "TSC2", "", "protein", "taxon:9606", "20260501", "GO_Central", "", ""]),
    ]) + "\n"
    with gzip.open(gaf_path, "wb") as gz:
        gz.write(gaf_content.encode("utf-8"))
    goa_dir = tmp_path / "goa_out"
    build_goa_tables(gaf_path, goa_dir, registry_db=reg_db, go_terms={"GO:0005737": "cytoplasm"})

    # 2. COMPARTMENTS (TSC2->GO:0005737 overlaps GOA & is suppressed; MTOR->GO:0005764 kept)
    jc_know = tmp_path / "human_compartment_knowledge_full.tsv"
    jc_know.write_text(
        "ENSP00000219476\tTSC2\tGO:0005737\tcytoplasm\tUniProtKB\tTAS\t4.5\n"
        "ENSP00000354558\tMTOR\tGO:0005764\tlysosome\tUniProtKB\tIDA\t4.0\n",
        encoding="utf-8",
    )
    jc_dir = tmp_path / "jc_out"
    build_jensen_compartments_tables(
        jc_dir, upstream_release="jensen_compartments@2026-11-27", knowledge_tsv=jc_know, ensp_tsv=ensp_tsv, go_obo=go_obo
    )

    # 3. TISSUES
    jt_know = tmp_path / "human_tissue_knowledge_full.tsv"
    jt_know.write_text("ENSP00000219476\tTSC2\tBTO:0000759\tliver\tUniProtKB\tCURATED\t4.0\n", encoding="utf-8")
    jt_exp = tmp_path / "human_tissue_experiments_full.tsv"
    jt_exp.write_text("ENSP00000298552\tTSC1\tBTO:0000575\thepatocyte\tRNA-seq\t9.5 TPM\t4.2\n", encoding="utf-8")
    jt_dir = tmp_path / "jt_out"
    build_jensen_tissues_tables(
        jt_dir,
        upstream_release="jensen_tissues@2026-11-27",
        knowledge_tsv=jt_know,
        experiments_tsv=jt_exp,
        ensp_tsv=ensp_tsv,
        bto_obo=bto_obo,
        uberon_obo=uberon_obo,
        cl_obo=cl_obo,
    )

    # 4. GWAS Catalog
    gwas_tsv = tmp_path / "gwas.tsv"
    gwas_tsv.write_text(
        "DATE\tPUBMEDID\tDISEASE/TRAIT\tCHR_ID\tCHR_POS\tMAPPED_GENE\tSNP_GENE_IDS\tSNPS\tSNP_ID_CURRENT\t"
        "STRONGEST SNP-RISK ALLELE\tP-VALUE\tOR or BETA\t95% CI (TEXT)\tMAPPED_TRAIT\tMAPPED_TRAIT_URI\tSTUDY ACCESSION\n"
        "2025-01-10\t35000000\ttuberous sclerosis\t16\t2047981\tTSC2\tENSG00000103197\trs12345\t12345\t"
        "rs12345-A\t1.5E-12\t0.42\t[0.3-0.5]\ttuberous sclerosis\thttp://purl.obolibrary.org/obo/MONDO_0001734\tGCST90001234\n",
        encoding="utf-8",
    )
    gw_dir = tmp_path / "gw_out"
    build_gwas_catalog_tables(gwas_tsv, gw_dir, upstream_release="gwas_catalog@2026-12-08")

    # 5. GTEx v10
    gx_eg = tmp_path / "Brain_Cortex.v10.eGenes.txt.gz"
    with gzip.open(gx_eg, "wb") as gz:
        gz.write(
            b"gene_id\tgene_name\tvariant_id\tpval_nominal\tslope\tpval_beta\tqval\n"
            b"ENSG00000103197.10\tTSC2\tchr16_2047981_A_G_b38\t1.5e-12\t0.42\t1.0e-10\t1.0e-8\n"
        )
    gx_dir = tmp_path / "gx_out"
    build_gtex_eqtl_tables(gx_dir, upstream_release="gtex_v10_eqtl@2024-11", egenes_files=[gx_eg])

    rel_dir = tmp_path / "full_p2_release"
    assert bbrel.main([
        "--out-dir", str(rel_dir),
        "--goa-dir", str(goa_dir),
        "--jensen-compartments-dir", str(jc_dir),
        "--jensen-tissues-dir", str(jt_dir),
        "--gwas-catalog-dir", str(gw_dir),
        "--gtex-eqtl-dir", str(gx_dir),
        "--release", "backbone-p2-test",
    ]) == 0

    v_sum = vbi.verify_backbone_import(rel_dir)
    assert set(v_sum["sources"]) == {
        "goa_human", "gtex_v10_eqtl", "gwas_catalog", "jensen_compartments", "jensen_tissues",
    }
    assert v_sum["counts"]["assertions"] == 5  # 1 GOA + 1 COMPARTMENTS (1 suppressed) + 1 TISSUES + 1 GWAS + 1 GTEx
    assert v_sum["counts"]["levels"] == 1
    assert v_sum["counts"]["variant_assertions"] == 2  # 1 GWAS + 1 GTEx lead
    assert v_sum["counts"]["phylogenetic_iba"] == 1

    # Verify GOA suppressed duplicate COMPARTMENTS row
    rel_excl = list(csv.DictReader((rel_dir / "exclusions.csv").open()))
    assert any(
        r["source"] == "jensen_compartments" and "aggregator row suppressed" in r["reason"] and int(r["count"]) == 1
        for r in rel_excl
    )

    # Verify isolated stdlib-only verifier (`python -I`) passes
    proc = subprocess.run(
        [sys.executable, "-I", str(VERIFIER_SCRIPT), str(rel_dir), "--json"],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == v_sum

    # Verify input_sha256 & input_bytes recorded for EVERY Phase 1 + Phase 2 direct source
    conn = sqlite3.connect(rel_dir / "a4b_backbone.sqlite")
    attr_shas = dict(conn.execute("SELECT source_id, input_sha256 FROM source_attributions").fetchall())
    conn.close()
    for sid in ("goa_human", "jensen_compartments", "jensen_tissues", "gwas_catalog", "gtex_v10_eqtl"):
        assert attr_shas[sid] and len(attr_shas[sid]) == 64

    # Hostile probes against verifier:
    # A. Legacy GNF in jensen_tissues levels (SQLite + Parquet + re-signed) refused
    gnf_dir = tmp_path / "hostile_gnf"
    shutil.copytree(rel_dir, gnf_dir)
    ltbl = pq.read_table(gnf_dir / "levels.parquet")
    lrows = ltbl.to_pylist()
    lrows[0]["datatype_id"] = "GNF"
    pq.write_table(pa.Table.from_pylist(lrows, schema=ltbl.schema), gnf_dir / "levels.parquet", compression="zstd")
    conn = sqlite3.connect(gnf_dir / "a4b_backbone.sqlite")
    conn.execute("UPDATE levels SET datatype_id = 'GNF'")
    conn.commit()
    conn.close()
    _resign_release(gnf_dir)
    with pytest.raises(ValueError, match="disallowed dataset"):
        vbi.verify_backbone_import(gnf_dir)

    # B. Root BTO:0000000 smuggled into assertions refused
    bto_root_dir = tmp_path / "hostile_bto_root"
    shutil.copytree(rel_dir, bto_root_dir)
    atbl = pq.read_table(bto_root_dir / "assertions.parquet")
    arows = atbl.to_pylist()
    idx_jt = next(i for i, r in enumerate(arows) if r["original_source"] == "jensen_tissues")
    arows[idx_jt]["object_id"] = "BTO:0000000"
    pq.write_table(pa.Table.from_pylist(arows, schema=atbl.schema), bto_root_dir / "assertions.parquet", compression="zstd")
    conn = sqlite3.connect(bto_root_dir / "a4b_backbone.sqlite")
    conn.execute("UPDATE assertions SET object_id = 'BTO:0000000' WHERE original_source = 'jensen_tissues'")
    conn.commit()
    conn.close()
    _resign_release(bto_root_dir)
    with pytest.raises(ValueError, match="uninformative root term"):
        vbi.verify_backbone_import(bto_root_dir)

    # C. dbGaP token smuggled into gtex_v10_eqtl variant_assertions refused
    dbgap_dir = tmp_path / "hostile_dbgap"
    shutil.copytree(rel_dir, dbgap_dir)
    vtbl = pq.read_table(dbgap_dir / "variant_assertions.parquet")
    vrows = vtbl.to_pylist()
    idx_gx = next(i for i, r in enumerate(vrows) if r["original_source"] == "gtex_v10_eqtl")
    vrows[idx_gx]["study_id"] = "GTEx_phs000424"
    pq.write_table(pa.Table.from_pylist(vrows, schema=vtbl.schema), dbgap_dir / "variant_assertions.parquet", compression="zstd")
    conn = sqlite3.connect(dbgap_dir / "a4b_backbone.sqlite")
    conn.execute("UPDATE variant_assertions SET study_id = 'GTEx_phs000424' WHERE original_source = 'gtex_v10_eqtl'")
    conn.commit()
    conn.close()
    _resign_release(dbgap_dir)
    with pytest.raises(ValueError, match="dbGaP/individual"):
        vbi.verify_backbone_import(dbgap_dir)

    # D. Invalid GCST study_id in gwas_catalog refused
    bad_gcst_dir = tmp_path / "hostile_gcst"
    shutil.copytree(rel_dir, bad_gcst_dir)
    vtbl = pq.read_table(bad_gcst_dir / "variant_assertions.parquet")
    vrows = vtbl.to_pylist()
    idx_gw = next(i for i, r in enumerate(vrows) if r["original_source"] == "gwas_catalog")
    vrows[idx_gw]["study_id"] = "FINNGEN_R11"
    pq.write_table(pa.Table.from_pylist(vrows, schema=vtbl.schema), bad_gcst_dir / "variant_assertions.parquet", compression="zstd")
    conn = sqlite3.connect(bad_gcst_dir / "a4b_backbone.sqlite")
    conn.execute("UPDATE variant_assertions SET study_id = 'FINNGEN_R11' WHERE original_source = 'gwas_catalog'")
    conn.commit()
    conn.close()
    _resign_release(bad_gcst_dir)
    with pytest.raises(ValueError, match="GCST"):
        vbi.verify_backbone_import(bad_gcst_dir)

    # E. Phase 2 source_attributions input_sha256 tamper refused
    sha_tamper = tmp_path / "hostile_p2_sha"
    shutil.copytree(rel_dir, sha_tamper)
    conn = sqlite3.connect(sha_tamper / "a4b_backbone.sqlite")
    conn.execute("UPDATE source_attributions SET input_sha256 = ? WHERE source_id = 'gwas_catalog'", ("0" * 64,))
    conn.commit()
    conn.close()
    _resign_release(sha_tamper)
    with pytest.raises(ValueError, match="input provenance mismatches"):
        vbi.verify_backbone_import(sha_tamper)


def test_backbone_pins_yaml_and_https_download_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "goa_human",
        "go_basic_obo",
        "bto_obo",
        "jensen_compartments_knowledge",
        "jensen_compartments_experiments",
        "jensen_tissues_knowledge",
        "jensen_tissues_experiments",
        "gwas_catalog_associations",
        "gwas_catalog_studies",
        "gtex_v10_eqtl",
    ):
        url, sha = load_source_pin(key)
        assert url.startswith("https://")
        assert sha is None  # Unpinned by default until live archive capture

    class _FakeResp:
        status = 200
        code = 200
        msg = "OK"

        def __init__(self, data: bytes, *, status: int = 200, headers: dict[str, str] | None = None):
            import email.message
            msg = email.message.Message()
            for k, v in (headers or {}).items():
                msg[k] = v
            self.headers = msg
            self.status = status
            self.code = status
            self._data = data
            self._pos = 0

        def info(self):
            return self.headers

        def geturl(self):
            return "https://download.jensenlab.org/human_compartment_knowledge_full.tsv"

        def read(self, n: int = -1) -> bytes:
            out = self._data[self._pos:] if n < 0 else self._data[self._pos:self._pos + n]
            self._pos += len(out)
            return out

        def close(self) -> None:
            return None

        def __enter__(self):
            return self

        def __exit__(self, *args: object):
            return None

    payload = b"ok-payload"
    good_sha = hashlib.sha256(payload).hexdigest()
    seen_ua: list[str] = []

    def fake_open(self, req):
        seen_ua.append(dict(req.header_items()).get("User-agent", ""))
        return _FakeResp(payload, headers={"Content-Length": str(len(payload))})

    import a4b.backbone_pins as bp
    monkeypatch.setattr(bp.urllib.request.HTTPSHandler, "https_open", fake_open)
    dest = download_pinned_https(
        tmp_path / "pinned.tsv",
        "https://download.jensenlab.org/human_compartment_knowledge_full.tsv",
        expected_sha256=good_sha,
    )
    assert dest.read_bytes() == payload
    assert seen_ua == [USER_AGENT]

    # Redirect refused
    monkeypatch.setattr(
        bp.urllib.request.HTTPSHandler, "https_open",
        lambda self, req: _FakeResp(b"", status=302, headers={"Location": "http://evil.example.org/x"}),
    )
    with pytest.raises(ValueError, match="redirect"):
        download_pinned_https(tmp_path / "redir.tsv", "https://download.jensenlab.org/x", expected_sha256=good_sha)


def test_audit_findings_1_to_5_security_and_verifier_gates(tmp_path: Path) -> None:
    from a4b.imports import load_backbone_sources
    from a4b.backbone_release import should_keep_jensen_knowledge_row

    # F1: GTEx embedded donor IDs, extra-tab VCF genotypes, and extra-tab malformed TSVs
    emb_eg = tmp_path / "Brain_Cortex.v10.eGenes.txt"
    emb_eg.write_text(
        "gene_id\tgene_name\tpval_nominal\tslope\tqval\n"
        "ENSG00000103197.10\tGTEX-1117F,GTEX-111CU\t1e-10\t0.3\t1e-8\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="donor/sample ID"):
        build_gtex_eqtl_tables(tmp_path / "gtex_emb", upstream_release="gtex_v10_eqtl@2024-11", egenes_files=[emb_eg])

    for bad_geno in ("0/1", "./.", "0/2", "1|0:DP"):
        extra_tab_eg = tmp_path / f"Liver_{bad_geno.replace('/', '_').replace('|', '_')}.v10.eGenes.txt"
        extra_tab_eg.write_text(
            "gene_id\tgene_name\tpval_nominal\tslope\tqval\n"
            f"ENSG00000103197.10\tTSC2\t1e-10\t0.3\t1e-8\t{bad_geno}\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="genotype call"):
            build_gtex_eqtl_tables(
                tmp_path / f"gtex_xtab_{hash(bad_geno)}",
                upstream_release="gtex_v10_eqtl@2024-11",
                egenes_files=[extra_tab_eg],
            )

    benign_xtab = tmp_path / "Lung.v10.eGenes.txt"
    benign_xtab.write_text(
        "gene_id\tgene_name\tpval_nominal\tslope\tqval\n"
        "ENSG00000103197.10\tTSC2\t1e-10\t0.3\t1e-8\textra_col\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="extra tab-separated"):
        build_gtex_eqtl_tables(
            tmp_path / "gtex_benign_xtab", upstream_release="gtex_v10_eqtl@2024-11", egenes_files=[benign_xtab]
        )

    # F1 in imports.validate_backbone_table: donor ID in variant_id or subject_name
    sources = load_backbone_sources()
    base_var = {k: None for k in BACKBONE_SCHEMAS["variant_assertions"].names}
    base_var.update(
        assertion_id="gx-1", variant_id="16_2047981_A_G", subject_id="ENSG00000103197",
        subject_type="gene", subject_name="TSC2", object_id="UBERON:0000956", object_type="tissue",
        relationship_source="gtex_v10.cis_eqtl", study_id="GTEx_v10_Brain_Cortex", project_id="GTEx-v10",
        p_value=1e-8, publication_ids=[], original_source="gtex_v10_eqtl", aggregator="direct",
        release="v10", upstream_release="gtex_v10_eqtl@v10", evidence_channel="cis_eqtl_summary",
        source_tier="T0", licence=sources["gtex_v10_eqtl"]["licence_as_read"], licence_layer="open_core",
    )
    for col, bad_val in (("variant_id", "GTEX-1117F-0226-SM-5GZZ7"), ("subject_name", "GTEX-1117F")):
        tbl = pa.Table.from_pylist([{**base_var, col: bad_val}], schema=BACKBONE_SCHEMAS["variant_assertions"])
        with pytest.raises(ValueError, match="dbGaP/individual"):
            validate_backbone_table(tbl, "variant_assertions", sources_table=sources)

    # F2: Jensen COMPARTMENTS IBA/non-HPA, TISSUES unlisted experiment Bgee, and all 3 GO roots
    for go_root in ("GO:0005575", "GO:0003674", "GO:0008150"):
        assert should_keep_jensen_knowledge_row("IDA", go_root, 5.0)[0] is False

    base_a = {k: None for k in BACKBONE_SCHEMAS["backbone_assertions"].names}
    base_a.update(
        assertion_id="j1", subject_id="ENSG00000103197", subject_type="gene",
        object_id="GO:0005737", object_type="cellular_component", relationship_source="located_in",
        original_source="jensen_compartments", aggregator="direct", release="r1", upstream_release="r1",
        evidence_channel="curated_knowledge", evidence_type="IDA", negated=False, publication_ids=[], source_tier="T0",
        source_detail=json.dumps({"channel_file": "knowledge", "source_db": "UniProtKB", "evidence_code": "IDA"}),
        licence=sources["jensen_compartments"]["licence_as_read"], licence_layer="open_core",
    )
    for patch in (
        {"evidence_type": "IBA", "source_detail": json.dumps({"channel_file": "knowledge", "source_db": "UniProtKB", "evidence_code": "IBA"})},
        {"evidence_type": "OtherDB", "source_detail": json.dumps({"channel_file": "experiments", "source_db": "OtherDB"})},
        {"object_id": "GO:0003674"},
        {"object_id": "GO:0008150"},
    ):
        tbl = pa.Table.from_pylist([{**base_a, **patch}], schema=BACKBONE_SCHEMAS["backbone_assertions"])
        with pytest.raises(ValueError):
            validate_backbone_table(tbl, "backbone_assertions", sources_table=sources)

    jt_bgee = {
        **base_a,
        "original_source": "jensen_tissues",
        "object_id": "UBERON:0002107",
        "object_type": "tissue",
        "relationship_source": "expressed_in",
        "evidence_channel": "baseline_expression",
        "evidence_type": "Bgee",
        "source_detail": json.dumps({"channel_file": "experiments", "source_db": "Bgee"}),
        "licence": sources["jensen_tissues"]["licence_as_read"],
    }
    with pytest.raises(ValueError, match="allowlisted source"):
        validate_backbone_table(
            pa.Table.from_pylist([jt_bgee], schema=BACKBONE_SCHEMAS["backbone_assertions"]),
            "backbone_assertions",
            sources_table=sources,
        )

    # F3: GTEx CLI multi-file pin bypass with bogus extra key refused
    eg1 = tmp_path / "Liver.v10.eGenes.txt"
    eg2 = tmp_path / "Lung.v10.eGenes.txt"
    valid_eg = "gene_id\tgene_name\tpval_nominal\tslope\tqval\nENSG00000103197\tTSC2\t1e-10\t0.2\t1e-8\n"
    eg1.write_text(valid_eg, encoding="utf-8")
    eg2.write_text(valid_eg, encoding="utf-8")
    sha1 = hashlib.sha256(eg1.read_bytes()).hexdigest()
    sha2 = hashlib.sha256(eg2.read_bytes()).hexdigest()
    assert bbgtex.main([
        "--egenes", str(eg1), "--egenes", str(eg2),
        "--out-dir", str(tmp_path / "gtex_pin_bypass"),
        "--upstream-release", "gtex_v10_eqtl@2024-11",
        "--expected-sha256", f"{eg1}={sha1}",
        "--expected-sha256", f"BOGUS_KEY={sha2}",
    ]) == 1

    # F4 & F10 & F1/F2 in verify_backbone_import on a real combined Phase 1+2 release
    ensp_tsv, _, reg_db = _write_sample_ensp_sources(tmp_path)
    go_obo = _write_sample_go_obo(tmp_path / "go-basic.obo")
    bto_obo, uberon_obo, cl_obo = _write_sample_bto_and_targets(tmp_path)
    jc_know = tmp_path / "human_compartment_knowledge_full.tsv"
    jc_know.write_text("ENSP00000354558\tMTOR\tGO:0005764\tlysosome\tUniProtKB\tIDA\t4.0\n", encoding="utf-8")
    jc_dir = tmp_path / "jc_out"
    build_jensen_compartments_tables(
        jc_dir, upstream_release="jensen_compartments@2026-11-27", knowledge_tsv=jc_know, ensp_tsv=ensp_tsv, go_obo=go_obo
    )
    jt_know = tmp_path / "human_tissue_knowledge_full.tsv"
    jt_know.write_text("ENSP00000219476\tTSC2\tBTO:0000759\tliver\tUniProtKB\tCURATED\t4.0\n", encoding="utf-8")
    jt_dir = tmp_path / "jt_out"
    build_jensen_tissues_tables(
        jt_dir,
        upstream_release="jensen_tissues@2026-11-27",
        knowledge_tsv=jt_know,
        ensp_tsv=ensp_tsv,
        bto_obo=bto_obo,
        uberon_obo=uberon_obo,
        cl_obo=cl_obo,
    )
    gx_eg = tmp_path / "Brain_Cortex.v10.eGenes.txt"
    gx_eg.write_text(
        "gene_id\tgene_name\tvariant_id\tpval_nominal\tslope\tpval_beta\tqval\n"
        "ENSG00000103197.10\tTSC2\tchr16_2047981_A_G_b38\t1.5e-12\t0.42\t1.0e-10\t1.0e-8\n",
        encoding="utf-8",
    )
    gx_dir = tmp_path / "gx_out"
    build_gtex_eqtl_tables(gx_dir, upstream_release="gtex_v10_eqtl@2024-11", egenes_files=[gx_eg])
    rel_dir = tmp_path / "rel_f_check"
    build_backbone_release(rel_dir, jensen_compartments_dir=jc_dir, jensen_tissues_dir=jt_dir, gtex_eqtl_dirs=[gx_dir])

    # F4: wiping Phase 2 input provenance refused
    wipe_dir = tmp_path / "rel_wipe_prov"
    shutil.copytree(rel_dir, wipe_dir)
    conn = sqlite3.connect(wipe_dir / "a4b_backbone.sqlite")
    conn.execute("UPDATE source_attributions SET input_sha256 = NULL, input_bytes = NULL WHERE source_id = 'jensen_compartments'")
    conn.commit()
    conn.close()
    bs = json.loads((wipe_dir / "build_summary.json").read_text(encoding="utf-8"))
    bs["inputs"].pop("jensen_compartments", None)
    (wipe_dir / "build_summary.json").write_text(json.dumps(bs, indent=2) + "\n", encoding="utf-8")
    _resign_release(wipe_dir)
    with pytest.raises(ValueError, match="missing valid input_sha256"):
        vbi.verify_backbone_import(wipe_dir)

    # F10: duplicate assertion_id in SQLite + Parquet refused
    dup_dir = tmp_path / "rel_dup_id"
    shutil.copytree(rel_dir, dup_dir)
    atbl = pq.read_table(dup_dir / "assertions.parquet")
    arows = atbl.to_pylist()
    dup_id = arows[0]["assertion_id"]
    arows[1]["assertion_id"] = dup_id
    pq.write_table(pa.Table.from_pylist(arows, schema=atbl.schema), dup_dir / "assertions.parquet", compression="zstd")
    conn = sqlite3.connect(dup_dir / "a4b_backbone.sqlite")
    conn.execute("UPDATE assertions SET assertion_id = ? WHERE rowid = 2", (dup_id,))
    conn.commit()
    conn.close()
    _resign_release(dup_dir)
    with pytest.raises(ValueError, match="duplicate assertion_id"):
        vbi.verify_backbone_import(dup_dir)

    # F1/F2/F8 in verify_backbone_import directly:
    # - P8_release_parent_dir_symlink
    sym_rel_parent = tmp_path / "sym_rel_parent"
    sym_rel_parent.symlink_to(tmp_path)
    with pytest.raises(ValueError, match="symlink"):
        vbi.verify_backbone_import(sym_rel_parent / "rel_f_check")

    # - P8_verifier_gtex_variant_id_donor
    gx_var_dir = tmp_path / "rel_gx_var_donor"
    shutil.copytree(rel_dir, gx_var_dir)
    vtbl = pq.read_table(gx_var_dir / "variant_assertions.parquet")
    vrows = vtbl.to_pylist()
    vrows[0]["variant_id"] = "GTEX-1117F-0226-SM-5GZZ7"
    pq.write_table(pa.Table.from_pylist(vrows, schema=vtbl.schema), gx_var_dir / "variant_assertions.parquet", compression="zstd")
    conn = sqlite3.connect(gx_var_dir / "a4b_backbone.sqlite")
    conn.execute("UPDATE variant_assertions SET variant_id = 'GTEX-1117F-0226-SM-5GZZ7'")
    conn.commit()
    conn.close()
    _resign_release(gx_var_dir)
    with pytest.raises(ValueError, match="dbGaP/individual"):
        vbi.verify_backbone_import(gx_var_dir)

    # - P8_jc_iba_in_verifier and P8_verifier_go_root_mf
    for tag, col, val in (
        ("jc_iba", "evidence_type", "IBA"),
        ("go_root_mf", "object_id", "GO:0003674"),
    ):
        d = tmp_path / f"rel_{tag}"
        shutil.copytree(rel_dir, d)
        at = pq.read_table(d / "assertions.parquet")
        rs = at.to_pylist()
        idx_jc = next(i for i, r in enumerate(rs) if r["original_source"] == "jensen_compartments")
        rs[idx_jc][col] = val
        pq.write_table(pa.Table.from_pylist(rs, schema=at.schema), d / "assertions.parquet", compression="zstd")
        conn = sqlite3.connect(d / "a4b_backbone.sqlite")
        conn.execute(f"UPDATE assertions SET {col} = ? WHERE original_source = 'jensen_compartments'", (val,))
        conn.commit()
        conn.close()
        _resign_release(d)
        with pytest.raises(ValueError):
            vbi.verify_backbone_import(d)

    # - P8_verifier_jt_unlisted_exp_assertions
    jt_bgee_dir = tmp_path / "rel_jt_bgee"
    shutil.copytree(rel_dir, jt_bgee_dir)
    at = pq.read_table(jt_bgee_dir / "assertions.parquet")
    rs = at.to_pylist()
    idx_jt = next(i for i, r in enumerate(rs) if r["original_source"] == "jensen_tissues")
    bgee_det = json.dumps({"channel_file": "experiments", "source_db": "Bgee"})
    rs[idx_jt]["evidence_type"] = "Bgee"
    rs[idx_jt]["source_detail"] = bgee_det
    pq.write_table(pa.Table.from_pylist(rs, schema=at.schema), jt_bgee_dir / "assertions.parquet", compression="zstd")
    conn = sqlite3.connect(jt_bgee_dir / "a4b_backbone.sqlite")
    conn.execute(
        "UPDATE assertions SET evidence_type = 'Bgee', source_detail = ? WHERE original_source = 'jensen_tissues'",
        (bgee_det,),
    )
    conn.commit()
    conn.close()
    _resign_release(jt_bgee_dir)
    with pytest.raises(ValueError, match="allowlisted source"):
        vbi.verify_backbone_import(jt_bgee_dir)

    # F10: NaN in validate_backbone_table refused
    nan_tbl = pa.Table.from_pylist([{**base_var, "p_value": float("nan")}], schema=BACKBONE_SCHEMAS["variant_assertions"])
    with pytest.raises(ValueError, match="non-finite"):
        validate_backbone_table(nan_tbl, "variant_assertions", require_open_core=False)

    # F5: download_pinned_https rejects arbitrary host, userinfo, IP literal, non-443 port, and control whitespace
    dummy_sha = "a" * 64
    for bad_url in (
        "https://evil.example.org/file.tsv",
        "https://user:pass" + "@" + "download.jensenlab.org/file.tsv",
        "https://127.0.0.1/file.tsv",
        "https://[::1]/file.tsv",
        "https://download.jensenlab.org:8443/file.tsv",
        "https://download.jensenlab.org/file\n.tsv",
    ):
        with pytest.raises(ValueError):
            download_pinned_https(tmp_path / "bad_dl.tsv", bad_url, expected_sha256=dummy_sha)


def test_audit_findings_6_to_9_gzbomb_gwas_symlinks_and_crosswalk_edges(tmp_path: Path) -> None:
    import tracemalloc
    from a4b.backbone_crosswalks import iter_bounded_lines

    # F6: 10 MiB single-line gzip bomb fails immediately with bounded RAM
    bomb_gz = tmp_path / "bomb_noline.txt.gz"
    with gzip.open(bomb_gz, "wb") as gz:
        gz.write(b"A" * (10 * 1024 * 1024))
    tracemalloc.start()
    try:
        with pytest.raises(ValueError, match="maximum length"):
            list(iter_bounded_lines(bomb_gz, max_line_bytes=128))
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak_bytes < 2 * 1024 * 1024

    # F7: GWAS hyphenated gene symbols (HLA-DRB1) and empty studies_tsv
    gwas_tsv = tmp_path / "gwas_hyphen.tsv"
    gwas_tsv.write_text(
        "DATE\tPUBMEDID\tDISEASE/TRAIT\tCHR_ID\tCHR_POS\tMAPPED_GENE\tSNP_GENE_IDS\tSNPS\tSNP_ID_CURRENT\t"
        "STRONGEST SNP-RISK ALLELE\tP-VALUE\tOR or BETA\t95% CI (TEXT)\tMAPPED_TRAIT\tMAPPED_TRAIT_URI\tSTUDY ACCESSION\n"
        "2025-01-10\t35000000\tarthritis\t6\t32578769\tHLA-DRB1\t\trs12345\t12345\t"
        "rs12345-A\t1e-10\t0.5\t\tarthritis\thttp://www.ebi.ac.uk/efo/EFO_0000685\tGCST90001234\n",
        encoding="utf-8",
    )
    gw_hyphen_out = tmp_path / "gw_hyphen_out"
    res_gw = build_gwas_catalog_tables(
        gwas_tsv,
        gw_hyphen_out,
        upstream_release="gwas_catalog@2026-12-08",
        symbol_to_ensg={"HLA-DRB1": "ENSG00000196126"},
    )
    assert res_gw["rows"]["variant_assertions"] == 1
    vrow = read_backbone_table(gw_hyphen_out / "variant_assertions.parquet", "variant_assertions").to_pylist()[0]
    assert vrow["subject_id"] == "ENSG00000196126" and vrow["subject_name"] == "HLA-DRB1"

    empty_studies = tmp_path / "empty_studies.tsv"
    empty_studies.write_text("STUDY ACCESSION\tPUBMEDID\n", encoding="utf-8")
    gw_empty_st = tmp_path / "gw_empty_studies"
    res_empty = build_gwas_catalog_tables(
        gwas_tsv,
        gw_empty_st,
        upstream_release="gwas_catalog@2026-12-08",
        studies_tsv=empty_studies,
        symbol_to_ensg={"HLA-DRB1": "ENSG00000196126"},
    )
    assert res_empty["rows"]["variant_assertions"] == 0

    # F8: Symlinked parent directory & forbidden parent directory names refused
    real_dir = tmp_path / "real_inputs"
    real_dir.mkdir()
    clean_tsv = real_dir / "clean.tsv"
    clean_tsv.write_text("ENSP00000219476\tTSC2\tGO:0005737\tcytoplasm\tUniProtKB\tIDA\t4.0\n", encoding="utf-8")
    sym_parent = tmp_path / "sym_parent"
    sym_parent.symlink_to(real_dir)
    ensp_tsv, _, _ = _write_sample_ensp_sources(tmp_path)
    with pytest.raises(ValueError, match="symlink"):
        build_jensen_compartments_tables(
            tmp_path / "jc_sym_p",
            upstream_release="jensen_compartments@2026-11-27",
            knowledge_tsv=sym_parent / "clean.tsv",
            ensp_tsv=ensp_tsv,
        )

    tm_dir = tmp_path / "human_textmining_dir"
    tm_dir.mkdir()
    tm_file = tm_dir / "clean.tsv"
    tm_file.write_text("x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="forbidden backbone filename"):
        build_jensen_compartments_tables(
            tmp_path / "jc_tm_dir",
            upstream_release="jensen_compartments@2026-11-27",
            knowledge_tsv=tm_file,
            ensp_tsv=ensp_tsv,
        )

    # F9: Multi-hop replaced_by + cycle detection + empty xref + comment header + Jensen NOT|IDA
    go_chain = tmp_path / "go_chain.obo"
    go_chain.write_text(
        """format-version: 1.2

[Term]
id: GO:0005737
name: cytoplasm
namespace: cellular_component

[Term]
id: GO:0090001
name: obs1
is_obsolete: true
replaced_by: GO:0090002

[Term]
id: GO:0090002
name: obs2
is_obsolete: true
replaced_by: GO:0005737

[Term]
id: GO:0090010
name: cyc1
is_obsolete: true
replaced_by: GO:0090011

[Term]
id: GO:0090011
name: cyc2
is_obsolete: true
replaced_by: GO:0090010
""",
        encoding="utf-8",
    )
    go = GoOntology.from_obo(go_chain)
    assert go.resolve_id("GO:0090001") == ("GO:0005737", None)
    assert go.resolve_id("GO:0090010")[0] is None
    assert "cyclic" in (go.resolve_id("GO:0090010")[1] or "")

    bto_chain = tmp_path / "bto_chain.obo"
    bto_chain.write_text(
        """format-version: 1.2

[Term]
id: BTO:0000759
name: liver
xref: ! empty xref must not crash

[Term]
id: BTO:0009100
name: bto_obs1
is_obsolete: true
replaced_by: BTO:0009101

[Term]
id: BTO:0009101
name: bto_obs2
is_obsolete: true
replaced_by: BTO:0000759
""",
        encoding="utf-8",
    )
    _, uberon_obo, _ = _write_sample_bto_and_targets(tmp_path)
    cw_chain = BtoCrosswalk.from_files(bto_obo=bto_chain, uberon_obo=uberon_obo)
    assert cw_chain.resolve("BTO:0009100").target_id == "UBERON:0002107"  # type: ignore[union-attr]

    ensp_comment = tmp_path / "ensp_comment.tsv"
    ensp_comment.write_text(
        "# BioMart export comment\n"
        "# Another comment\n"
        "symbol\tgene_id\tprotein_id\n"
        "TSC2\tENSG00000103197\tENSP00000219476\n",
        encoding="utf-8",
    )
    res_cmt = EnspGeneResolver.from_tsv(ensp_comment)
    assert res_cmt.resolve_ensp("ENSP00000219476") == ("ENSG00000103197", "TSC2")

    jc_not = tmp_path / "jc_not.tsv"
    jc_not.write_text(
        "ENSP00000219476\tTSC2\tGO:0005737\tcytoplasm\tUniProtKB\tNOT|IDA\t4.5\n"
        "ENSP00000219476\tTSC2\tGO:0005737\tcytoplasm\tUniProtKB\tNOT|IEA\t4.5\n"
        "ENSP00000219476\tTSC2\tGO:0005737\tcytoplasm\tUniProtKB\tNOT\t4.5\n",
        encoding="utf-8",
    )
    jc_not_out = tmp_path / "jc_not_out"
    build_jensen_compartments_tables(
        jc_not_out, upstream_release="jensen_compartments@2026-11-27", knowledge_tsv=jc_not, resolver=res_cmt
    )
    not_rows = read_backbone_table(jc_not_out / "assertions.parquet", "backbone_assertions").to_pylist()
    assert len(not_rows) == 1
    assert not_rows[0]["negated"] is True
    assert not_rows[0]["relationship_source"] == "NOT|located_in"
    assert not_rows[0]["relationship_type"] is None
    assert not_rows[0]["evidence_type"] == "IDA"


def test_b1_b2_b3_b5_and_f_fixes(tmp_path: Path) -> None:
    from a4b._common import prepare_out_dir
    from a4b.backbone_crosswalks import BtoCrosswalk, EnspGeneResolver, GtexTissueMapper
    from a4b.imports import load_backbone_sources

    ensp_tsv, _, _ = _write_sample_ensp_sources(tmp_path)
    go_obo = _write_sample_go_obo(tmp_path / "go-basic.obo")
    bto_obo, uberon_obo, cl_obo = _write_sample_bto_and_targets(tmp_path)

    # B1 (with owner ruling 29a): COMPARTMENTS allow-list keeps GO_OPEN_CORE_CODES + CURATED, rejects ISS/ISO/IGC/RCA/NAS/ND and textmining-shaped rows
    jc_b1 = tmp_path / "human_compartment_knowledge_full.tsv"
    jc_b1.write_text(
        "\n".join([
            "ENSP00000219476\tTSC2\tGO:0005737\tcytoplasm\tUniProtKB\tIDA\t4.5",
            "ENSP00000298552\tTSC1\tGO:0005634\tnucleus\tUniProtKB\tCURATED\t4.0",
            "ENSP00000298552\tTSC1\tGO:0005634\tnucleus\tUniProtKB\tISS\t4.0",
            "ENSP00000298552\tTSC1\tGO:0005634\tnucleus\tGO_Central\tISO\t4.0",
            "ENSP00000298552\tTSC1\tGO:0005634\tnucleus\tGO_Central\tIGC\t4.0",
            "ENSP00000298552\tTSC1\tGO:0005634\tnucleus\tGO_Central\tRCA\t4.0",
            "ENSP00000298552\tTSC1\tGO:0005634\tnucleus\tGO_Central\tNAS\t4.0",
            "ENSP00000298552\tTSC1\tGO:0005634\tnucleus\tGO_Central\tND\t4.0",
            "ENSP00000298552\tTSC1\tGO:0005634\tnucleus\t5.21\t2.605\t3.0",
            "ENSP00000298552\tTSC1\tGO:0005634\tnucleus\tUnreviewedDB\tIDA\t4.0",
        ]) + "\n",
        encoding="utf-8",
    )
    jc_b1_out = tmp_path / "jc_b1_out"
    jc_sum = build_jensen_compartments_tables(
        jc_b1_out,
        upstream_release="jensen_compartments@2026-11-27",
        knowledge_tsv=jc_b1,
        ensp_tsv=ensp_tsv,
        go_obo=go_obo,
    )
    assert jc_sum["rows"]["backbone_assertions"] == 2
    jc_b1_rows = read_backbone_table(jc_b1_out / "assertions.parquet", "backbone_assertions").to_pylist()
    assert {r["evidence_type"] for r in jc_b1_rows} == {"IDA", "CURATED"}
    jc_excl = {r["reason"]: int(r["count"]) for r in csv.DictReader((jc_b1_out / "exclusions.csv").open())}
    for code in ("ISS", "ISO", "IGC", "RCA", "NAS", "ND", "2.605"):
        assert jc_excl[f"excluded disallowed evidence code {code!r} in Jensen knowledge"] == 1
    assert jc_excl["excluded unreviewed source_db 'UnreviewedDB' in Jensen knowledge"] == 1

    # B1 verifier / validate_backbone_table gates (CURATED allowed under 29a; ISS/textmining/unreviewed rejected)
    sources = load_backbone_sources()
    assert "Owner ruling 2026-12-11 (29b)" in sources["gtex_v10_eqtl"]["note"]
    base_jc = {k: None for k in BACKBONE_SCHEMAS["backbone_assertions"].names}
    base_jc.update(
        assertion_id="jc-b1-1", subject_id="ENSG00000103197", subject_type="gene",
        object_id="GO:0005737", object_type="cellular_component", relationship_source="located_in",
        original_source="jensen_compartments", aggregator="direct", release="r1", upstream_release="r1",
        evidence_channel="curated_knowledge", evidence_type="IDA", negated=False, publication_ids=[],
        source_tier="T0", licence=sources["jensen_compartments"]["licence_as_read"], licence_layer="open_core",
    )
    validate_backbone_table(
        pa.Table.from_pylist([{
            **base_jc,
            "evidence_type": "CURATED",
            "source_detail": json.dumps({"channel_file": "knowledge", "source_db": "UniProtKB", "evidence_code": "CURATED"}),
        }], schema=BACKBONE_SCHEMAS["backbone_assertions"]),
        "backbone_assertions",
        sources_table=sources,
    )
    for bad_patch in (
        {"evidence_type": "ISS", "source_detail": json.dumps({"channel_file": "knowledge", "source_db": "UniProtKB", "evidence_code": "ISS"})},
        {"evidence_type": "TextMining", "source_detail": json.dumps({"channel_file": "textmining", "source_db": "TextMining"})},
        {"evidence_type": "Approved", "source_detail": json.dumps({"source_db": "OtherDB", "source_score": "Approved"})},
        {"evidence_type": "IDA", "source_detail": json.dumps({"channel_file": "knowledge", "source_db": "5.21", "evidence_code": "IDA"})},
        {"evidence_type": "IDA", "source_detail": json.dumps({"channel_file": "knowledge", "source_db": "UniProtKB", "evidence_code": "IDA", "evidence_codes": ["ISS"]})},
    ):
        with pytest.raises(ValueError):
            validate_backbone_table(
                pa.Table.from_pylist([{**base_jc, **bad_patch}], schema=BACKBONE_SCHEMAS["backbone_assertions"]),
                "backbone_assertions",
                sources_table=sources,
            )

    # B2: open_targets overall survives alongside gwas_catalog; aggregator row for direct source is suppressed
    ot_row = {
        **base_jc,
        "assertion_id": "ot-b2-1",
        "object_id": "MONDO:0001734",
        "object_type": "disease",
        "relationship_source": "associated_with",
        "original_source": "open_targets",
        "aggregator": "open_targets",
        "evidence_channel": sources["open_targets"]["evidence_channel"],
        "evidence_type": "overall",
        "source_detail": json.dumps({"combines_datasources": ["eva"]}),
        "licence": sources["open_targets"]["licence_as_read"],
    }
    ot_agg_gwas = {
        **ot_row,
        "assertion_id": "ot-agg-gwas-1",
        "original_source": "gwas_catalog",
        "evidence_channel": sources["gwas_catalog"]["evidence_channel"],
        "evidence_type": "gwas_curated_top_hit",
        "source_detail": json.dumps({"from_aggregator": True}),
        "licence": sources["gwas_catalog"]["licence_as_read"],
    }
    ot_pq = tmp_path / "ot_b2.parquet"
    pq.write_table(pa.Table.from_pylist([ot_row, ot_agg_gwas], schema=BACKBONE_SCHEMAS["backbone_assertions"]), ot_pq)
    gw_b2_tsv = tmp_path / "gwas_b2.tsv"
    gw_b2_tsv.write_text(
        "DATE\tPUBMEDID\tDISEASE/TRAIT\tCHR_ID\tCHR_POS\tMAPPED_GENE\tSNP_GENE_IDS\tSNPS\tSNP_ID_CURRENT\t"
        "STRONGEST SNP-RISK ALLELE\tP-VALUE\tOR or BETA\t95% CI (TEXT)\tMAPPED_TRAIT\tMAPPED_TRAIT_URI\tSTUDY ACCESSION\n"
        "2025-01-10\t35000000\ttuberous sclerosis\t16\t2047981\tTSC2\tENSG00000103197\trs12345\t12345\t"
        "rs12345-A\t1.5E-12\t0.42\t[0.3-0.5]\ttuberous sclerosis\thttp://purl.obolibrary.org/obo/MONDO_0001734\tGCST90001234\n",
        encoding="utf-8",
    )
    gw_b2_dir = tmp_path / "gw_b2"
    build_gwas_catalog_tables(gw_b2_tsv, gw_b2_dir, upstream_release="gwas_catalog@2026-12-08")
    rel_b2 = tmp_path / "rel_b2"
    build_backbone_release(rel_b2, gwas_catalog_dir=gw_b2_dir, extra_assertions_files=[ot_pq])
    rel_b2_rows = read_backbone_table(rel_b2 / "assertions.parquet", "backbone_assertions").to_pylist()
    assert {r["assertion_id"] for r in rel_b2_rows if r["original_source"] == "open_targets"} == {"ot-b2-1"}
    assert any(r["original_source"] == "gwas_catalog" and r["aggregator"] == "direct" for r in rel_b2_rows)
    assert not any(r["assertion_id"] == "ot-agg-gwas-1" for r in rel_b2_rows)

    # B3 + F6: unmatched quotes never swallow rows & formula cells in exclusions.csv are neutralized
    gw_quote_tsv = tmp_path / "gwas_quote.tsv"
    gw_quote_tsv.write_text(
        "DATE\tPUBMEDID\tDISEASE/TRAIT\tCHR_ID\tCHR_POS\tMAPPED_GENE\tSNP_GENE_IDS\tSNPS\tSNP_ID_CURRENT\t"
        "STRONGEST SNP-RISK ALLELE\tP-VALUE\tOR or BETA\t95% CI (TEXT)\tMAPPED_TRAIT\tMAPPED_TRAIT_URI\tSTUDY ACCESSION\n"
        '2025-01-10\t35000000\t"unclosed quote\t16\t2047981\tTSC2\tENSG00000103197\trs12345\t12345\trs12345-A\t1E-10\t0.4\t\tts\thttp://purl.obolibrary.org/obo/MONDO_0001734\tGCST90001234\n'
        '2025-01-10\t35000001\tformula\t16\t2047982\tTSC2\tENSG00000103197\trs12346\t12346\trs12346-A\t1E-10\t0.4\t\tts\thttp://purl.obolibrary.org/obo/MONDO_0001734\t=HYPERLINK("http://x","y")\n'
        '2025-01-10\t35000002\tok\t9\t135772000\tTSC1\tENSG00000165699\trs67890\t67890\trs67890-G\t1E-10\t0.4\t\tasthma\thttp://www.ebi.ac.uk/efo/EFO_0000270\tGCST90001235\n',
        encoding="utf-8",
    )
    gw_q_out = tmp_path / "gw_q_out"
    q_sum = build_gwas_catalog_tables(gw_quote_tsv, gw_q_out, upstream_release="gwas_catalog@2026-12-08")
    assert q_sum["total_input_rows"] == 3
    assert q_sum["rows"]["variant_assertions"] == 2
    q_excl = list(csv.DictReader((gw_q_out / "exclusions.csv").open()))
    assert sum(int(r["count"]) for r in q_excl) == 1
    assert all(not r["examples"] or r["examples"][0] not in "=+-@\t\r" for r in q_excl)

    # B5: placeholder / missing upstream_release refused in builders & CLIs; GTEx _b37 refused
    with pytest.raises(ValueError, match="placeholder"):
        build_jensen_compartments_tables(
            tmp_path / "jc_ph", upstream_release="jensen_compartments@v1", knowledge_tsv=jc_b1, ensp_tsv=ensp_tsv
        )
    with pytest.raises(ValueError, match="placeholder"):
        build_jensen_tissues_tables(
            tmp_path / "jt_ph",
            upstream_release="jensen_tissues@v1",
            knowledge_tsv=tmp_path / "human_tissue_knowledge_full.tsv",
            ensp_tsv=ensp_tsv,
            bto_obo=bto_obo,
            uberon_obo=uberon_obo,
        )
    with pytest.raises(ValueError, match="placeholder"):
        build_gwas_catalog_tables(gw_b2_tsv, tmp_path / "gw_ph", upstream_release="gwas_catalog@v1")
    with pytest.raises(SystemExit) as se:
        bbgwas.main(["--associations-tsv", str(gw_b2_tsv), "--out-dir", str(tmp_path / "gw_nourel")])
    assert se.value.code != 0

    b37_eg = tmp_path / "Liver.v10.eGenes.txt.gz"
    with gzip.open(b37_eg, "wb") as gz:
        gz.write(b"gene_id\tgene_name\tvariant_id\tpval_nominal\tslope\tpval_beta\tqval\nENSG00000103197.4\tTSC2\tchr1_1000000_A_G_b37\t1e-12\t0.4\t1e-10\t1e-8\n")
    with pytest.raises(ValueError, match="non-GRCh38"):
        build_gtex_eqtl_tables(tmp_path / "gx_b37", upstream_release="gtex_v10_eqtl@2024-11", egenes_files=[b37_eg])

    # F2 & F3: mapping inputs hashed & GTEx input_sha256 path-independent
    ensp2 = tmp_path / "ensp2.tsv"
    ensp2.write_text("ensp_id\tensg_id\tsymbol\nENSP00000219476\tENSG00000165699\tTSC1\n", encoding="utf-8")
    jc_m1 = build_jensen_compartments_tables(
        tmp_path / "jc_m1", upstream_release="jensen_compartments@2026-11-27", knowledge_tsv=jc_b1, ensp_tsv=ensp_tsv
    )
    jc_m2 = build_jensen_compartments_tables(
        tmp_path / "jc_m2", upstream_release="jensen_compartments@2026-11-27", knowledge_tsv=jc_b1, ensp_tsv=ensp2
    )
    assert jc_m1["input_sha256"] != jc_m2["input_sha256"]

    d_a, d_b = tmp_path / "gx_a", tmp_path / "gx_b"
    d_a.mkdir()
    d_b.mkdir()
    for d in (d_a, d_b):
        (d / "Liver.v10.eGenes.txt").write_text("gene_id\tgene_name\tvariant_id\tpval_nominal\tslope\tpval_beta\tqval\nENSG00000103197.4\tTSC2\tchr1_10_A_G_b38\t1e-12\t0.4\t1e-10\t1e-8\n", encoding="utf-8")
        (d / "Lung.v10.eGenes.txt").write_text("gene_id\tgene_name\tvariant_id\tpval_nominal\tslope\tpval_beta\tqval\nENSG00000165699.4\tTSC1\tchr1_20_C_T_b38\t1e-12\t0.4\t1e-10\t1e-8\n", encoding="utf-8")
    ga = build_gtex_eqtl_tables(tmp_path / "gx_out_a", upstream_release="gtex_v10_eqtl@2024-11", egenes_files=[d_a / "Liver.v10.eGenes.txt", d_a / "Lung.v10.eGenes.txt"])
    gb = build_gtex_eqtl_tables(tmp_path / "gx_out_b", upstream_release="gtex_v10_eqtl@2024-11", egenes_files=[d_b / "Liver.v10.eGenes.txt", d_b / "Lung.v10.eGenes.txt"])
    assert ga["input_sha256"] == gb["input_sha256"]

    # F4: GTEx eGenes row missing all significance values excluded
    nosig_eg = tmp_path / "Liver_nosig.v10.eGenes.txt"
    nosig_eg.write_text("gene_id\tgene_name\tvariant_id\tpval_nominal\tslope\tpval_beta\tqval\nENSG00000103197.4\tTSC2\tchr1_10_A_G_b38\t\t0.4\t\t\n", encoding="utf-8")
    ns_sum = build_gtex_eqtl_tables(tmp_path / "gx_ns", upstream_release="gtex_v10_eqtl@2024-11", egenes_files=[nosig_eg], tissue_override="Liver")
    assert ns_sum["rows"]["backbone_assertions"] == 0
    assert any("missing qval, pval_beta, and pval_nominal" in e["reason"] and e["count"] == 1 for e in ns_sum["exclusions"])

    # F5: GWAS haplotype & non-canonical IDs excluded
    hap_tsv = tmp_path / "gwas_hap.tsv"
    hap_tsv.write_text(
        "DATE\tPUBMEDID\tDISEASE/TRAIT\tCHR_ID\tCHR_POS\tMAPPED_GENE\tSNP_GENE_IDS\tSNPS\tSNP_ID_CURRENT\t"
        "STRONGEST SNP-RISK ALLELE\tP-VALUE\tOR or BETA\t95% CI (TEXT)\tMAPPED_TRAIT\tMAPPED_TRAIT_URI\tSTUDY ACCESSION\n"
        "2025-01-10\t35000000\tt\t\t\tTSC2\tENSG00000103197\trs1 x rs2\t\trs1-A\t1E-10\t0.4\t\tt\thttp://purl.obolibrary.org/obo/MONDO_0001734\tGCST90001234\n"
        "2025-01-10\t35000000\tt\t1\t100\tTSC2\tENSG00000103197\t\t\trs1-A\t1E-10\t0.4\t\tt\thttp://purl.obolibrary.org/obo/MONDO_0001734\tGCST90001235\n",
        encoding="utf-8",
    )
    hap_sum = build_gwas_catalog_tables(hap_tsv, tmp_path / "gw_hap", upstream_release="gwas_catalog@2026-12-08")
    assert hap_sum["rows"]["variant_assertions"] == 0
    assert sum(e["count"] for e in hap_sum["exclusions"]) == 2

    # F7: prepare_out_dir allows symlinked ancestor while refusing symlinked target out_dir
    real_parent = tmp_path / "real_parent"
    real_parent.mkdir()
    link_parent = tmp_path / "link_parent"
    link_parent.symlink_to(real_parent)
    out_ok = prepare_out_dir(link_parent / "views", ["edges_open_core.sqlite"])
    assert out_ok.is_dir()
    link_target = tmp_path / "link_target"
    link_target.symlink_to(real_parent)
    with pytest.raises(ValueError, match="symlink"):
        prepare_out_dir(link_target, ["edges_open_core.sqlite"])

    # F15: malformed mapping rows counted explicitly
    bad_ensp = tmp_path / "bad_ensp.tsv"
    bad_ensp.write_text("ensp_id\tensg_id\tsymbol\nSHORT_LINE\nBAD_ENSP\tBAD_ENSG\tX\nENSP00000219476\tENSG00000103197\tTSC2\n", encoding="utf-8")
    r_bad = EnspGeneResolver.from_tsv(bad_ensp)
    assert sum(r_bad.skipped_counts.values()) == 2
    bad_cw = tmp_path / "bad_cw.tsv"
    bad_cw.write_text("bto_id\ttarget_id\nINVALID\tUBERON:0002107\nBTO:0000000\tUBERON:0002107\nBTO:0000759\tUBERON:0002107\n", encoding="utf-8")
    cw_bad = BtoCrosswalk.from_files(bto_obo=bto_obo, crosswalk_tsv=bad_cw)
    assert sum(cw_bad.skipped_counts.values()) == 2
    bad_gt = tmp_path / "bad_gt.tsv"
    bad_gt.write_text("tissue\tbiosample_id\n\tUBERON:0002107\nLiver\tUBERON:0002107\n", encoding="utf-8")
    gt_bad = GtexTissueMapper.from_tsv(bad_gt)
    assert sum(gt_bad.skipped_counts.values()) == 1


def test_kill_remaining_p2_mutants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from a4b.backbone_crosswalks import iter_bounded_lines, hash_regular_file, verify_file_sha256

    ensp_tsv, _, _ = _write_sample_ensp_sources(tmp_path)
    go_obo = _write_sample_go_obo(tmp_path / "go-basic.obo")
    bto_obo, uberon_obo, cl_obo = _write_sample_bto_and_targets(tmp_path)

    # j_comp_go_format_off & j_nonfinite_score_ok
    bad_go_fmt = tmp_path / "jc_bad_fmt.tsv"
    bad_go_fmt.write_text("ENSP00000219476\tTSC2\tNOT_A_GO\tbad\tUniProtKB\tIDA\t4.0\n", encoding="utf-8")
    s_fmt = build_jensen_compartments_tables(
        tmp_path / "jc_fmt_out", upstream_release="jensen_compartments@2026-11-27", knowledge_tsv=bad_go_fmt, ensp_tsv=ensp_tsv
    )
    assert any(e["reason"] == "invalid GO ID format" and e["count"] == 1 for e in s_fmt["exclusions"])
    nan_jc = tmp_path / "jc_nan.tsv"
    nan_jc.write_text("ENSP00000219476\tTSC2\tGO:0005737\tcyto\tUniProtKB\tIDA\tnan\n", encoding="utf-8")
    with pytest.raises(ValueError, match="non-finite numeric score"):
        build_jensen_compartments_tables(
            tmp_path / "jc_nan_out", upstream_release="jensen_compartments@2026-11-27", knowledge_tsv=nan_jc, ensp_tsv=ensp_tsv
        )

    # j_tis_exp_root_kept & j_tis_level_dedup_off
    class _StubBto:
        skipped_counts: dict[str, int] = {}
        skipped_examples: dict[str, list[str]] = {}

        def content_sha256(self) -> tuple[str, int]:
            return "a" * 64, 1

        def resolve(self, bid: str):
            from a4b.backbone_crosswalks import BtoMapping
            return BtoMapping(bid, bid, "x", "UBERON:0002107", "liver", "tissue", "stub")

        def explain_unmapped(self, bid: str) -> str:
            return "unmapped"

    jt_exp_dup = tmp_path / "human_tissue_experiments_full.tsv"
    jt_exp_dup.write_text(
        "ENSP00000219476\tTSC2\tBTO:0000000\troot\tHPA\tHigh\t5.0\n"
        "ENSP00000219476\tTSC2\tBTO:0000759\tliver\tHPA\tHigh\t4.5\n"
        "ENSP00000219476\tTSC2\tBTO:0000759\tliver\tHPA\tMedium\t3.0\n",
        encoding="utf-8",
    )
    jt_dup_out = tmp_path / "jt_dup_out"
    jt_dup_sum = build_jensen_tissues_tables(
        jt_dup_out,
        upstream_release="jensen_tissues@2026-11-27",
        experiments_tsv=jt_exp_dup,
        ensp_tsv=ensp_tsv,
        bto_crosswalk=_StubBto(),  # type: ignore[arg-type]
    )
    assert jt_dup_sum["rows"]["backbone_levels"] == 1
    jt_dup_excl = {e["reason"]: e["count"] for e in jt_dup_sum["exclusions"]}
    assert jt_dup_excl["uninformative root ontology term BTO:0000000"] == 1
    assert jt_dup_excl["duplicate Jensen tissue level row collapsed"] == 1

    # x_gzip_bomb_cap_off, x_sha_check_off, x_hash_nonregular_ok, x_open_forbidden_name_ok
    bomb_multi = tmp_path / "bomb_multi.txt.gz"
    with gzip.open(bomb_multi, "wb") as gz:
        gz.write(b"abcd\n" * 600)
    with pytest.raises(ValueError, match="decompressed content exceeds"):
        list(iter_bounded_lines(bomb_multi, max_bytes=200, max_line_bytes=128))
    reg_f = tmp_path / "reg_sha.tsv"
    reg_f.write_text("hello\n", encoding="utf-8")
    with pytest.raises(ValueError, match="sha256 mismatch"):
        verify_file_sha256(reg_f, "0" * 64)
    fifo_f = tmp_path / "fifo_hash"
    os.mkfifo(fifo_f)
    with pytest.raises(ValueError, match="not a regular file"):
        hash_regular_file(fifo_f)
    tm_open = tmp_path / "human_textmining_probe.tsv"
    tm_open.write_text("x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="forbidden backbone filename"):
        list(iter_bounded_lines(tm_open))

    # x_go_obsolete_first_replacement, x_crosswalk_conflict_ok, x_gtex_mapper_non_uberon_ok, x_sqlite_taxon_filter_off
    go_multi_rep = tmp_path / "go_multi_rep.obo"
    go_multi_rep.write_text(
        "format-version: 1.2\n\n[Term]\nid: GO:0005737\nname: cytoplasm\n\n"
        "[Term]\nid: GO:0090055\nname: obs\nis_obsolete: true\nreplaced_by: GO:0005737\nreplaced_by: GO:0005634\n",
        encoding="utf-8",
    )
    assert GoOntology.from_obo(go_multi_rep).resolve_id("GO:0090055")[0] is None
    conf_cw = tmp_path / "conf_cw.tsv"
    conf_cw.write_text("bto_id\ttarget_id\nBTO:0000759\tUBERON:0002107\nBTO:0000759\tUBERON:0002048\n", encoding="utf-8")
    with pytest.raises(ValueError, match="conflicting crosswalk"):
        BtoCrosswalk.from_files(bto_obo=bto_obo, crosswalk_tsv=conf_cw)
    with pytest.raises(ValueError, match="UBERON/CL"):
        GtexTissueMapper({"Liver": ("BTO:0000759", "liver", "tissue")})
    mouse_db = tmp_path / "mouse_reg.sqlite"
    conn = sqlite3.connect(mouse_db)
    conn.executescript("CREATE TABLE terms (seq INTEGER PRIMARY KEY, id TEXT UNIQUE, type TEXT, taxon TEXT, record TEXT); CREATE TABLE keys (key TEXT, seq INTEGER, rank INTEGER);")
    conn.execute("INSERT INTO terms VALUES (0, 'ENSG00000103197', 'gene', 'NCBITaxon:10090', '{\"name\":\"Tsc2\"}')")
    conn.execute("INSERT INTO keys VALUES ('ensp:ENSP00000219476', 0, 1)")
    conn.commit()
    conn.close()
    assert EnspGeneResolver.from_sqlite(mouse_db).resolve_ensp("ENSP00000219476") is None

    # w_max_p_off, w_effect_nonfinite_ok, w_prefer_efo_over_mondo, w_variant_dedup_off, w_assertion_worst_p, w_symlink_check_off, w_forbidden_name_off
    gw_mut_tsv = tmp_path / "gwas_mut.tsv"
    gw_mut_tsv.write_text(
        "DATE\tPUBMEDID\tDISEASE/TRAIT\tCHR_ID\tCHR_POS\tMAPPED_GENE\tSNP_GENE_IDS\tSNPS\tSNP_ID_CURRENT\t"
        "STRONGEST SNP-RISK ALLELE\tP-VALUE\tOR or BETA\t95% CI (TEXT)\tMAPPED_TRAIT\tMAPPED_TRAIT_URI\tSTUDY ACCESSION\n"
        "2025-01-10\t35000000\tt\t16\t2047981\tTSC2\tENSG00000103197\trs12345\t12345\trs12345-A\t1e-3\t0.4\t\tt\thttp://www.ebi.ac.uk/efo/EFO_0000270, http://purl.obolibrary.org/obo/MONDO_0001734\tGCST90001234\n"
        "2025-01-10\t35000000\tt\t16\t2047981\tTSC2\tENSG00000103197\trs12345\t12345\trs12345-A\t1e-12\t0.4\t\tt\thttp://www.ebi.ac.uk/efo/EFO_0000270, http://purl.obolibrary.org/obo/MONDO_0001734\tGCST90001234\n"
        "2025-01-10\t35000000\tt\t16\t2047981\tTSC2\tENSG00000103197\trs12345\t12345\trs12345-A\t1e-6\t0.4\t\tt\thttp://www.ebi.ac.uk/efo/EFO_0000270, http://purl.obolibrary.org/obo/MONDO_0001734\tGCST90001235\n"
        "2025-01-10\t35000000\tt\t16\t2047981\tTSC2\tENSG00000103197\trs12345\t12345\trs12345-A\t1e-12\t0.4\t\tt\thttp://www.ebi.ac.uk/efo/EFO_0000270, http://purl.obolibrary.org/obo/MONDO_0001734\tGCST90001234\n"
        "2025-01-10\t35000000\tt\t16\t2047981\tTSC2\tENSG00000103197\trs12346\t12346\trs12346-A\t1e-10\tNaN\t\tt\thttp://purl.obolibrary.org/obo/MONDO_0001734\tGCST90001236\n",
        encoding="utf-8",
    )
    gw_mut_out = tmp_path / "gw_mut_out"
    gw_mut_sum = build_gwas_catalog_tables(
        gw_mut_tsv, gw_mut_out, upstream_release="gwas_catalog@2026-12-08", max_p_value=1e-5
    )
    assert gw_mut_sum["rows"]["variant_assertions"] == 2
    assert gw_mut_sum["rows"]["backbone_assertions"] == 1
    gw_a = read_backbone_table(gw_mut_out / "assertions.parquet", "backbone_assertions").to_pylist()[0]
    assert gw_a["object_id"] == "MONDO:0001734"
    assert gw_a["score"] == pytest.approx(12.0)
    gw_m_excl = {e["reason"]: e["count"] for e in gw_mut_sum["exclusions"]}
    assert gw_m_excl["p-value above max_p_value (1e-05)"] == 1
    assert gw_m_excl["non-finite effect size (OR or BETA)"] == 1
    assert gw_m_excl["duplicate GWAS variant-gene-trait-study row collapsed"] == 1

    sym_gw = tmp_path / "sym_gw.tsv"
    sym_gw.symlink_to(gw_mut_tsv)
    with pytest.raises(ValueError, match="symlink"):
        build_gwas_catalog_tables(sym_gw, tmp_path / "gw_sym_out", upstream_release="gwas_catalog@2026-12-08")
    tm_gw = tmp_path / "gwas_textmining.tsv"
    tm_gw.write_text("x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="forbidden backbone filename"):
        build_gwas_catalog_tables(
            tm_gw,
            tmp_path / "gw_tm_out",
            upstream_release="gwas_catalog@2026-12-08",
            expected_associations_sha256="0" * 64,
        )

    # t_forbidden_ext_off, t_forbidden_col_off, t_donor_header_off, t_qval_range_off, t_sp_pval_filter_off, t_ensg_accepts_other_species, t_variant_dedup_off, t_sp_required_cols_shrunk
    bad_ext = tmp_path / "Liver.v10.vcf.gz"
    bad_ext.write_text("x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="extension refused"):
        check_gtex_source_file(bad_ext)
    col_only = tmp_path / "Liver.v10.eGenes.txt"
    col_only.write_text("gene_id\tpval_nominal\tslope\tqval\tSAMPID\nENSG00000103197\t1e-10\t0.2\t1e-8\tbenign\n", encoding="utf-8")
    with pytest.raises(ValueError, match="column 'SAMPID' refused"):
        build_gtex_eqtl_tables(tmp_path / "gx_col_only", upstream_release="gtex_v10_eqtl@2024-11", egenes_files=[col_only])
    donor_hdr = tmp_path / "Lung.v10.eGenes.txt"
    donor_hdr.write_text("gene_id\tpval_nominal\tslope\tqval\tGTEX-1117F-0226-SM-5GZZ7\nENSG00000103197\t1e-10\t0.2\t1e-8\tbenign\n", encoding="utf-8")
    with pytest.raises(ValueError, match="donor/sample column"):
        build_gtex_eqtl_tables(tmp_path / "gx_donor_hdr", upstream_release="gtex_v10_eqtl@2024-11", egenes_files=[donor_hdr])

    sp_bad_cols = tmp_path / "Liver.v10.signif_variant_gene_pairs.txt"
    sp_bad_cols.write_text("variant_id\tgene_id\tpval_nominal\nchr1_10_A_G_b38\tENSG00000103197\t1e-8\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing required GTEx signif_pairs columns"):
        build_gtex_eqtl_tables(tmp_path / "gx_sp_cols", upstream_release="gtex_v10_eqtl@2024-11", signif_pairs_files=[sp_bad_cols])

    eg_mut = tmp_path / "Artery_Aorta.v10.eGenes.txt"
    eg_mut.write_text(
        "gene_id\tgene_name\tvariant_id\tpval_nominal\tslope\tpval_beta\tqval\n"
        "ENSG00000103197.10\tTSC2\tchr1_10_A_G_b38\t1e-10\t0.3\t1e-9\t1e-8\n"
        "ENSG00000165699.10\tTSC1\tchr1_20_C_T_b38\t1e-10\t0.3\t1e-9\t1.5\n",
        encoding="utf-8",
    )
    sp_mut = tmp_path / "Artery_Aorta.v10.signif_variant_gene_pairs.txt"
    sp_mut.write_text(
        "variant_id\tgene_id\tgene_name\tpval_nominal\tslope\n"
        "chr1_10_A_G_b38\tENSG00000103197.10\tTSC2\t1e-12\t0.4\n"
        "chr1_30_G_A_b38\tENSG00000103197.10\tTSC2\t1e-3\t0.4\n"
        "chr1_40_G_A_b38\tENSMUSG00000000001\tTsc2\t1e-10\t0.4\n",
        encoding="utf-8",
    )
    gx_mut_sum = build_gtex_eqtl_tables(
        tmp_path / "gx_mut_out",
        upstream_release="gtex_v10_eqtl@2024-11",
        egenes_files=[eg_mut],
        signif_pairs_files=[sp_mut],
        max_qval=1.0,
        max_pval=1e-5,
    )
    assert gx_mut_sum["rows"]["variant_assertions"] == 1
    gx_m_excl = {e["reason"]: e["count"] for e in gx_mut_sum["exclusions"]}
    assert gx_m_excl["non-finite or out-of-range qval/pval"] == 1
    assert gx_m_excl["cis-eQTL pval above 1e-05"] == 1
    assert gx_m_excl["invalid or non-Ensembl gene_id"] == 1
    assert gx_m_excl["duplicate GTEx variant-gene-tissue row collapsed"] == 1

    # r_direct_source_mismatch_ok, r_summary_source_id_off, r_direct_dir_forbidden_name_off
    jc_ok = tmp_path / "jc_rel_ok"
    jc_in = tmp_path / "human_compartment_knowledge_full.tsv"
    jc_in.write_text("ENSP00000219476\tTSC2\tGO:0005737\tcytoplasm\tUniProtKB\tIDA\t4.5\n", encoding="utf-8")
    build_jensen_compartments_tables(
        jc_ok, upstream_release="jensen_compartments@2026-11-27", knowledge_tsv=jc_in, ensp_tsv=ensp_tsv
    )
    jc_tm_name = tmp_path / "jc_textmining_dir"
    jc_tm_name.mkdir()
    with pytest.raises(ValueError, match="forbidden backbone filename"):
        build_backbone_release(tmp_path / "rel_tm_dir", jensen_compartments_dir=jc_tm_name)

    jc_bad_sid = tmp_path / "jc_bad_sid"
    shutil.copytree(jc_ok, jc_bad_sid)
    bs_sid = json.loads((jc_bad_sid / "build_summary.json").read_text())
    bs_sid["source_id"] = "other"
    (jc_bad_sid / "build_summary.json").write_text(json.dumps(bs_sid), encoding="utf-8")
    with pytest.raises(ValueError, match="source_id"):
        build_backbone_release(tmp_path / "rel_bad_sid", jensen_compartments_dir=jc_bad_sid)

    jc_bad_row_src = tmp_path / "jc_bad_row_src"
    shutil.copytree(jc_ok, jc_bad_row_src)
    jtbl = pq.read_table(jc_bad_row_src / "assertions.parquet")
    jrows = jtbl.to_pylist()
    sources = load_backbone_sources()
    jrows[0]["original_source"] = "goa_human"
    jrows[0]["evidence_channel"] = "curated_experimental"
    jrows[0]["evidence_type"] = "IDA"
    jrows[0]["source_detail"] = json.dumps({"evidence_code": "IDA"})
    jrows[0]["licence"] = sources["goa_human"]["licence_as_read"]
    pq.write_table(pa.Table.from_pylist(jrows, schema=jtbl.schema), jc_bad_row_src / "assertions.parquet", compression="zstd")
    with pytest.raises(ValueError, match="unexpected original_source"):
        build_backbone_release(tmp_path / "rel_bad_rsrc", jensen_compartments_dir=jc_bad_row_src)

    # i_jt_level_dataset_off, i_pvalue_range_off, i_gcst_off
    bad_lvl = {
        "level_id": "l1", "feature_id": "ENSG00000103197", "feature_name": "TSC2",
        "tissue_id": "UBERON:0002107", "tissue_name": "liver", "tissue_from_source": "BTO:0000759",
        "cell_type_id": None, "cell_type_name": None, "cell_type_from_source": None,
        "value": 4.0, "statistic": "confidence_score", "unit": "jensen_confidence_score", "datatype_id": "GNF",
        "original_source": "jensen_tissues", "aggregator": "direct", "release": "r1",
        "source_tier": "T0", "licence": sources["jensen_tissues"]["licence_as_read"],
        "licence_layer": "open_core", "evidence_channel": "baseline_expression", "upstream_release": "r1",
    }
    with pytest.raises(ValueError, match="disallowed dataset"):
        validate_backbone_table(pa.Table.from_pylist([bad_lvl], schema=BACKBONE_SCHEMAS["backbone_levels"]), "backbone_levels", sources_table=sources)

    base_var = {k: None for k in BACKBONE_SCHEMAS["variant_assertions"].names}
    base_var.update(
        assertion_id="gw-1", variant_id="rs12345", subject_id="ENSG00000103197",
        subject_type="gene", object_id="MONDO:0001734", object_type="disease",
        relationship_source="gwas_catalog.curated_association", study_id="GCST90001234",
        p_value=1.5, publication_ids=[], original_source="gwas_catalog", aggregator="direct",
        release="r1", upstream_release="r1", evidence_channel="gwas_curated_top_hit",
        source_tier="T0", licence=sources["gwas_catalog"]["licence_as_read"], licence_layer="open_core",
    )
    with pytest.raises(ValueError, match="out of"):
        validate_backbone_table(pa.Table.from_pylist([base_var], schema=BACKBONE_SCHEMAS["variant_assertions"]), "variant_assertions", sources_table=sources)
    with pytest.raises(ValueError, match="GCST"):
        validate_backbone_table(pa.Table.from_pylist([{**base_var, "p_value": 1e-8, "study_id": "FINNGEN_R11"}], schema=BACKBONE_SCHEMAS["variant_assertions"]), "variant_assertions", sources_table=sources)

    # v_pvalue_range_off, v_dup_id_sqlite_off, v_dup_id_parquet_off, v_forbidden_root_name_off
    gw_rel_dir = tmp_path / "gw_rel_dir"
    gw_rel_in = tmp_path / "gwas_rel_in.tsv"
    gw_rel_in.write_text(
        "DATE\tPUBMEDID\tDISEASE/TRAIT\tCHR_ID\tCHR_POS\tMAPPED_GENE\tSNP_GENE_IDS\tSNPS\tSNP_ID_CURRENT\t"
        "STRONGEST SNP-RISK ALLELE\tP-VALUE\tOR or BETA\t95% CI (TEXT)\tMAPPED_TRAIT\tMAPPED_TRAIT_URI\tSTUDY ACCESSION\n"
        "2025-01-10\t35000000\td1\t16\t2047981\tTSC2\tENSG00000103197\trs12345\t12345\trs12345-A\t1e-10\t0.4\t\td1\thttp://purl.obolibrary.org/obo/MONDO_0001734\tGCST90001234\n"
        "2025-01-10\t35000001\td2\t9\t135772000\tTSC1\tENSG00000165699\trs67890\t67890\trs67890-G\t1e-10\t0.4\t\td2\thttp://www.ebi.ac.uk/efo/EFO_0000270\tGCST90001235\n",
        encoding="utf-8",
    )
    build_gwas_catalog_tables(gw_rel_in, gw_rel_dir, upstream_release="gwas_catalog@2026-12-08")
    rel_v = tmp_path / "rel_v_base"
    build_backbone_release(rel_v, jensen_compartments_dir=jc_ok, gwas_catalog_dir=gw_rel_dir)

    rel_tm_root = tmp_path / "rel_textmining_root"
    shutil.copytree(rel_v, rel_tm_root)
    with pytest.raises(ValueError, match="forbidden backbone filename"):
        vbi.verify_backbone_import(rel_tm_root)

    rel_jc_exp = tmp_path / "rel_jc_exp_otherdb"
    shutil.copytree(rel_v, rel_jc_exp)
    at_exp = pq.read_table(rel_jc_exp / "assertions.parquet")
    ar_exp = at_exp.to_pylist()
    bad_exp_det = json.dumps({"channel_file": "experiments", "source_db": "OtherDB", "ensp_id": "ENSP00000219476"})
    for row in ar_exp:
        if row["original_source"] == "jensen_compartments":
            row["evidence_type"] = "OtherDB"
            row["source_detail"] = bad_exp_det
    pq.write_table(pa.Table.from_pylist(ar_exp, schema=at_exp.schema), rel_jc_exp / "assertions.parquet", compression="zstd")
    c = sqlite3.connect(rel_jc_exp / "a4b_backbone.sqlite")
    c.execute(
        "UPDATE assertions SET evidence_type = 'OtherDB', source_detail = ? WHERE original_source = 'jensen_compartments'",
        (bad_exp_det,),
    )
    c.commit()
    c.close()
    _resign_release(rel_jc_exp)
    with pytest.raises(ValueError, match="HPA allowlist"):
        vbi.verify_backbone_import(rel_jc_exp)

    rel_pv = tmp_path / "rel_bad_pv"
    shutil.copytree(rel_v, rel_pv)
    vt = pq.read_table(rel_pv / "variant_assertions.parquet")
    vr = vt.to_pylist()
    vr[0]["p_value"] = 1.5
    pq.write_table(pa.Table.from_pylist(vr, schema=vt.schema), rel_pv / "variant_assertions.parquet", compression="zstd")
    c = sqlite3.connect(rel_pv / "a4b_backbone.sqlite")
    c.execute("UPDATE variant_assertions SET p_value = 1.5 WHERE assertion_id = ?", (vr[0]["assertion_id"],))
    c.commit()
    c.close()
    _resign_release(rel_pv)
    with pytest.raises(ValueError, match="out of \\[0, 1\\]"):
        vbi.verify_backbone_import(rel_pv)

    rel_dup_sql = tmp_path / "rel_dup_sql"
    shutil.copytree(rel_v, rel_dup_sql)
    c = sqlite3.connect(rel_dup_sql / "a4b_backbone.sqlite")
    aid0 = c.execute("SELECT assertion_id FROM assertions ORDER BY rowid LIMIT 1").fetchone()[0]
    c.execute("UPDATE assertions SET assertion_id = ?", (aid0,))
    c.commit()
    c.close()
    _resign_release(rel_dup_sql)
    with pytest.raises(ValueError, match="duplicate assertion_id"):
        vbi.verify_backbone_import(rel_dup_sql)

    rel_dup_pq = tmp_path / "rel_dup_pq"
    shutil.copytree(rel_v, rel_dup_pq)
    at = pq.read_table(rel_dup_pq / "assertions.parquet")
    ar = at.to_pylist()
    ar[1]["assertion_id"] = ar[0]["assertion_id"]
    pq.write_table(pa.Table.from_pylist(ar, schema=at.schema), rel_dup_pq / "assertions.parquet", compression="zstd")
    _resign_release(rel_dup_pq)
    with pytest.raises(ValueError, match="contains duplicate assertion_id"):
        vbi.verify_backbone_import(rel_dup_pq)

    # p_https_off, p_length_cap_off, p_sha_mismatch_ok, p_truncation_ok
    import a4b.backbone_pins as bp
    good_payload = b"0123456789"
    good_sha = hashlib.sha256(good_payload).hexdigest()
    with pytest.raises(ValueError, match="https://"):
        download_pinned_https(tmp_path / "p_http.tsv", "http://download.jensenlab.org/x", expected_sha256=good_sha)

    class _FakeResp2:
        status = 200
        code = 200
        msg = "OK"

        def __init__(self, data: bytes, headers: dict[str, str] | None = None):
            import email.message
            msg = email.message.Message()
            for k, v in (headers or {}).items():
                msg[k] = v
            self.headers = msg
            self._data = data
            self._pos = 0

        def info(self):
            return self.headers

        def geturl(self):
            return "https://download.jensenlab.org/x"

        def read(self, n: int = -1) -> bytes:
            out = self._data[self._pos:] if n < 0 else self._data[self._pos:self._pos + n]
            self._pos += len(out)
            return out

        def close(self) -> None:
            return None

        def __enter__(self):
            return self

        def __exit__(self, *args: object):
            return None

    monkeypatch.setattr(bp.urllib.request.HTTPSHandler, "https_open", lambda self, req: _FakeResp2(good_payload))
    with pytest.raises(ValueError, match="exceeds maximum size"):
        download_pinned_https(
            tmp_path / "p_cap.tsv", "https://download.jensenlab.org/x", expected_sha256=good_sha, max_bytes=4
        )
    monkeypatch.setattr(bp.urllib.request.HTTPSHandler, "https_open", lambda self, req: _FakeResp2(good_payload, {"Content-Length": "10"}))
    with pytest.raises(ValueError, match="mismatch"):
        download_pinned_https(
            tmp_path / "p_sha.tsv", "https://download.jensenlab.org/x", expected_sha256="f" * 64
        )
    monkeypatch.setattr(bp.urllib.request.HTTPSHandler, "https_open", lambda self, req: _FakeResp2(b"short", {"Content-Length": "10"}))
    with pytest.raises(ValueError, match="Truncated"):
        download_pinned_https(
            tmp_path / "p_trunc.tsv", "https://download.jensenlab.org/x", expected_sha256=good_sha
        )


def test_kan299_backbone_followups_f1_to_f8(tmp_path: Path) -> None:
    from a4b.imports import load_backbone_sources

    ensp_tsv, _, _ = _write_sample_ensp_sources(tmp_path)
    go_obo = _write_sample_go_obo(tmp_path / "go-basic.obo")
    bto_obo, uberon_obo, cl_obo = _write_sample_bto_and_targets(tmp_path)
    sources = load_backbone_sources()

    # F1: GTEx variant IDs that do not match _GTEX_VAR_RE must be refused rather than emitted verbatim as GRCh38
    for idx, bad_vid in enumerate((
        "chr1_1000000_A_G_b37.1",
        "chr1_1000000_A_G_37",
        "1_1000000_A_G_GRCh37p13",
        "1:1000000:A:G",
    )):
        eg_dir = tmp_path / f"f1_eg_in_{idx}"
        eg_dir.mkdir()
        eg_bad = eg_dir / "Liver.v10.eGenes.txt"
        eg_bad.write_text(
            "gene_id\tgene_name\tvariant_id\tpval_nominal\tslope\tpval_beta\tqval\n"
            f"ENSG00000103197.4\tTSC2\t{bad_vid}\t1e-12\t0.4\t1e-10\t1e-8\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError):
            build_gtex_eqtl_tables(
                tmp_path / f"gx_f1_eg_{idx}", upstream_release="gtex_v10_eqtl@2024-11", egenes_files=[eg_bad]
            )
    sp_bad = tmp_path / "Liver.v10.signif_variant_gene_pairs.txt"
    sp_bad.write_text(
        "variant_id\tgene_id\tgene_name\tpval_nominal\tslope\n"
        "1:1000000:A:G\tENSG00000103197.4\tTSC2\t1e-10\t0.3\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        build_gtex_eqtl_tables(
            tmp_path / "gx_f1_sp", upstream_release="gtex_v10_eqtl@2024-11", signif_pairs_files=[sp_bad]
        )

    # F2: require_upstream_release enforces non-empty, non-placeholder, <source_id>@ prefix, and date/version token
    eg_ok = tmp_path / "Liver.v10.eGenes.txt"
    eg_ok.write_text(
        "gene_id\tgene_name\tvariant_id\tpval_nominal\tslope\tpval_beta\tqval\n"
        "ENSG00000103197.4\tTSC2\tchr1_1000000_A_G_b38\t1e-12\t0.4\t1e-10\t1e-8\n",
        encoding="utf-8",
    )
    for empty_rel in ("", "   "):
        with pytest.raises(ValueError, match="explicit non-empty"):
            build_gtex_eqtl_tables(
                tmp_path / f"gx_empty_{len(empty_rel)}", upstream_release=empty_rel, egenes_files=[eg_ok]
            )
    for bad_rel in (
        "x",
        "v10",
        "gwas_catalog@2026-12-08",
        "gtex_v10_eqtl@v10",
        "gtex_v10_eqtl@v1",
        "gtex_v10_eqtl@unknown",
        "gtex_v10_eqtl@2024-99",
    ):
        with pytest.raises(ValueError):
            build_gtex_eqtl_tables(
                tmp_path / f"gx_badrel_{hash(bad_rel) & 0xFFFF}", upstream_release=bad_rel, egenes_files=[eg_ok]
            )
    eg_ok_sha = hashlib.sha256(eg_ok.read_bytes()).hexdigest()
    with pytest.raises(SystemExit) as se_gtex:
        bbgtex.main(["--egenes", str(eg_ok), "--out-dir", str(tmp_path / "gx_cli_nourel"), "--expected-sha256", eg_ok_sha])
    assert se_gtex.value.code != 0

    jc_in = tmp_path / "human_compartment_knowledge_full.tsv"
    jc_in.write_text("ENSP00000219476\tTSC2\tGO:0005737\tcytoplasm\tUniProtKB\tida\t4.5\n", encoding="utf-8")
    with pytest.raises(ValueError, match="must start with"):
        build_jensen_compartments_tables(
            tmp_path / "jc_wrong_src", upstream_release="gwas_catalog@2026-12-08", knowledge_tsv=jc_in, ensp_tsv=ensp_tsv
        )

    # F7: lowercase/mixed-case Jensen evidence codes normalized consistently before emit & pass validation
    jc_case_in = tmp_path / "jc_case.tsv"
    jc_case_in.write_text(
        "ENSP00000219476\tTSC2\tGO:0005737\tcytoplasm\tUniProtKB\tida\t4.5\n"
        "ENSP00000298552\tTSC1\tGO:0005634\tnucleus\tUniProtKB\tNOT|Ida\t4.0\n"
        "ENSP00000298552\tTSC1\tGO:0005764\tlysosome\tUniProtKB\tiss\t4.0\n",
        encoding="utf-8",
    )
    jc_case_out = tmp_path / "jc_case_out"
    jc_case_sum = build_jensen_compartments_tables(
        jc_case_out, upstream_release="jensen_compartments@2026-11-27", knowledge_tsv=jc_case_in, ensp_tsv=ensp_tsv, go_obo=go_obo
    )
    assert jc_case_sum["rows"]["backbone_assertions"] == 2
    jc_case_rows = read_backbone_table(jc_case_out / "assertions.parquet", "backbone_assertions").to_pylist()
    assert all(r["evidence_type"] == "IDA" for r in jc_case_rows)
    assert all(json.loads(r["source_detail"])["evidence_code"] == "IDA" for r in jc_case_rows)
    assert any(r["negated"] is True and r["relationship_source"] == "NOT|located_in" for r in jc_case_rows)

    # F6: Jensen TISSUES knowledge builder allow-list + case normalization + validate_backbone_table gates
    jt_f6_in = tmp_path / "human_tissue_knowledge_full.tsv"
    jt_f6_in.write_text(
        "ENSP00000219476\tTSC2\tBTO:0000759\tliver\tUniProtKB\tcurated\t4.5\n"
        "ENSP00000298552\tTSC1\tBTO:0000575\thepatocyte\tHPA\tNOT|ida\t4.2\n"
        "ENSP00000298552\tTSC1\tBTO:0000759\tliver\tOtherDB\tIDA\t4.0\n"
        "ENSP00000298552\tTSC1\tBTO:0000759\tliver\tReactome\tIDA\t4.0\n"
        "ENSP00000298552\tTSC1\tBTO:0000759\tliver\tUniProtKB\tISS\t4.0\n",
        encoding="utf-8",
    )
    jt_f6_out = tmp_path / "jt_f6_out"
    jt_f6_sum = build_jensen_tissues_tables(
        jt_f6_out,
        upstream_release="jensen_tissues@2026-11-27",
        knowledge_tsv=jt_f6_in,
        ensp_tsv=ensp_tsv,
        bto_obo=bto_obo,
        uberon_obo=uberon_obo,
        cl_obo=cl_obo,
    )
    assert jt_f6_sum["rows"]["backbone_assertions"] == 2
    jt_f6_excl = {e["reason"]: e["count"] for e in jt_f6_sum["exclusions"]}
    assert jt_f6_excl["excluded unreviewed source_db 'OtherDB' in Jensen knowledge"] == 1
    assert jt_f6_excl["excluded unreviewed source_db 'Reactome' in Jensen knowledge"] == 1
    assert jt_f6_excl["excluded disallowed evidence code 'ISS' in Jensen knowledge"] == 1
    jt_f6_rows = read_backbone_table(jt_f6_out / "assertions.parquet", "backbone_assertions").to_pylist()
    assert {r["evidence_type"] for r in jt_f6_rows} == {"CURATED", "IDA"}

    # F3 & F6: validate_backbone_table B1 gates for jensen_compartments & jensen_tissues
    base_jc = {k: None for k in BACKBONE_SCHEMAS["backbone_assertions"].names}
    base_jc.update(
        assertion_id="b1-jc", subject_id="ENSG00000103197", subject_type="gene",
        object_id="GO:0005737", object_type="cellular_component", relationship_source="located_in",
        original_source="jensen_compartments", aggregator="direct", release="r1", upstream_release="r1",
        evidence_channel="curated_knowledge", evidence_type="IDA", negated=False, publication_ids=[],
        source_tier="T0", licence=sources["jensen_compartments"]["licence_as_read"], licence_layer="open_core",
    )
    for match_rx, patch in (
        ("channel_file", {"source_detail": json.dumps({"channel_file": "textmining", "source_db": "UniProtKB", "evidence_code": "IDA"})}),
        ("channel_file", {"source_detail": json.dumps({"source_db": "UniProtKB", "evidence_code": "IDA"})}),
        ("must match evidence_type", {"source_detail": json.dumps({"channel_file": "knowledge", "source_db": "UniProtKB", "evidence_code": "TAS"})}),
    ):
        with pytest.raises(ValueError, match=match_rx):
            validate_backbone_table(
                pa.Table.from_pylist([{**base_jc, **patch}], schema=BACKBONE_SCHEMAS["backbone_assertions"]),
                "backbone_assertions",
                sources_table=sources,
            )

    base_jt = {
        **base_jc,
        "assertion_id": "b1-jt",
        "object_id": "UBERON:0002107",
        "object_type": "tissue",
        "relationship_source": "expressed_in",
        "original_source": "jensen_tissues",
        "evidence_channel": "baseline_expression",
        "evidence_type": "CURATED",
        "licence": sources["jensen_tissues"]["licence_as_read"],
    }
    for match_rx, patch in (
        ("channel_file", {"source_detail": json.dumps({"channel_file": "textmining", "source_db": "UniProtKB", "evidence_code": "CURATED"})}),
        ("channel_file", {"source_detail": json.dumps({"source_db": "OtherDB", "evidence_code": "CURATED"})}),
        ("not allowlisted", {"source_detail": json.dumps({"channel_file": "knowledge", "source_db": "OtherDB", "evidence_code": "CURATED"})}),
        ("not allowlisted", {"source_detail": json.dumps({"channel_file": "knowledge", "source_db": "Reactome", "evidence_code": "CURATED"})}),
        ("not allowlisted", {"evidence_type": "ISS", "source_detail": json.dumps({"channel_file": "knowledge", "source_db": "UniProtKB", "evidence_code": "ISS"})}),
        ("must match evidence_type", {"source_detail": json.dumps({"channel_file": "knowledge", "source_db": "UniProtKB", "evidence_code": "IDA"})}),
        ("evidence_codes holds disallowed", {"source_detail": json.dumps({"channel_file": "knowledge", "source_db": "UniProtKB", "evidence_code": "CURATED", "evidence_codes": ["ISS"]})}),
    ):
        with pytest.raises(ValueError, match=match_rx):
            validate_backbone_table(
                pa.Table.from_pylist([{**base_jt, **patch}], schema=BACKBONE_SCHEMAS["backbone_assertions"]),
                "backbone_assertions",
                sources_table=sources,
            )

    # F3, F5, F6: verify_backbone_import B1 checks on jensen_compartments & jensen_tissues + LICENSE-DATA.md 29b note
    gx_ok_dir = tmp_path / "gx_f5_ok"
    build_gtex_eqtl_tables(gx_ok_dir, upstream_release="gtex_v10_eqtl@2024-11", egenes_files=[eg_ok])
    rel_f3 = tmp_path / "rel_f3_f5_f6"
    build_backbone_release(
        rel_f3,
        jensen_compartments_dir=jc_case_out,
        jensen_tissues_dir=jt_f6_out,
        gtex_eqtl_dirs=[gx_ok_dir],
    )
    lic_txt = (rel_f3 / "LICENSE-DATA.md").read_text(encoding="utf-8")
    assert "Owner ruling 2026-12-11 (29b)" in lic_txt
    assert "Open Targets attribution" in lic_txt

    def _tamper_assertion(tag: str, src_id: str, ev_type: str, det_obj: dict[str, Any]) -> Path:
        d = tmp_path / f"tamper_{tag}"
        shutil.copytree(rel_f3, d)
        det_s = json.dumps(det_obj)
        at = pq.read_table(d / "assertions.parquet")
        rs = at.to_pylist()
        for r in rs:
            if r["original_source"] == src_id:
                r["evidence_type"] = ev_type
                r["source_detail"] = det_s
        pq.write_table(pa.Table.from_pylist(rs, schema=at.schema), d / "assertions.parquet", compression="zstd")
        conn = sqlite3.connect(d / "a4b_backbone.sqlite")
        conn.execute(
            "UPDATE assertions SET evidence_type = ?, source_detail = ? WHERE original_source = ?",
            (ev_type, det_s, src_id),
        )
        conn.commit()
        conn.close()
        _resign_release(d)
        return d

    for tag, src_id, ev_type, det_obj, match_rx in (
        ("jc_ch", "jensen_compartments", "IDA", {"channel_file": "textmining", "source_db": "UniProtKB", "evidence_code": "IDA"}, "channel_file"),
        ("jc_no_ch", "jensen_compartments", "IDA", {"source_db": "OtherDB", "evidence_code": "IDA"}, "channel_file"),
        ("jc_sdb", "jensen_compartments", "IDA", {"channel_file": "knowledge", "source_db": "5.21", "evidence_code": "IDA"}, "not allowlisted"),
        ("jc_code", "jensen_compartments", "ISS", {"channel_file": "knowledge", "source_db": "UniProtKB", "evidence_code": "ISS"}, "not allowlisted"),
        ("jc_match", "jensen_compartments", "IDA", {"channel_file": "knowledge", "source_db": "UniProtKB", "evidence_code": "TAS"}, "must match evidence_type"),
        ("jc_codes", "jensen_compartments", "IDA", {"channel_file": "knowledge", "source_db": "UniProtKB", "evidence_code": "IDA", "evidence_codes": ["ISS"]}, "evidence_codes holds disallowed"),
        ("jt_ch", "jensen_tissues", "CURATED", {"channel_file": "textmining", "source_db": "UniProtKB", "evidence_code": "CURATED"}, "channel_file"),
        ("jt_no_ch", "jensen_tissues", "CURATED", {"source_db": "OtherDB", "evidence_code": "CURATED"}, "channel_file"),
        ("jt_sdb", "jensen_tissues", "CURATED", {"channel_file": "knowledge", "source_db": "OtherDB", "evidence_code": "CURATED"}, "not allowlisted"),
        ("jt_code", "jensen_tissues", "ISS", {"channel_file": "knowledge", "source_db": "UniProtKB", "evidence_code": "ISS"}, "not allowlisted"),
        ("jt_match", "jensen_tissues", "CURATED", {"channel_file": "knowledge", "source_db": "UniProtKB", "evidence_code": "IDA"}, "must match evidence_type"),
        ("jt_codes", "jensen_tissues", "CURATED", {"channel_file": "knowledge", "source_db": "UniProtKB", "evidence_code": "CURATED", "evidence_codes": ["ISS"]}, "evidence_codes holds disallowed"),
    ):
        bad_rel = _tamper_assertion(tag, src_id, ev_type, det_obj)
        with pytest.raises(ValueError, match=match_rx):
            vbi.verify_backbone_import(bad_rel)

    # F4: QUOTE_NONE in GWAS studies, GTEx eGenes, and BtoCrosswalk TSV readers
    gw_q_assoc = tmp_path / "gw_q_assoc.tsv"
    gw_q_assoc.write_text(
        "DATE\tPUBMEDID\tDISEASE/TRAIT\tCHR_ID\tCHR_POS\tMAPPED_GENE\tSNP_GENE_IDS\tSNPS\tSNP_ID_CURRENT\t"
        "STRONGEST SNP-RISK ALLELE\tP-VALUE\tOR or BETA\t95% CI (TEXT)\tMAPPED_TRAIT\tMAPPED_TRAIT_URI\tSTUDY ACCESSION\n"
        "2025-01-10\t35000000\td1\t16\t2047981\tTSC2\tENSG00000103197\trs12345\t12345\trs12345-A\t1e-10\t0.4\t\td1\thttp://purl.obolibrary.org/obo/MONDO_0001734\tGCST90001234\n"
        "2025-01-10\t35000001\td2\t9\t135772000\tTSC1\tENSG00000165699\trs67890\t67890\trs67890-G\t1e-10\t0.4\t\td2\thttp://www.ebi.ac.uk/efo/EFO_0000270\tGCST90001235\n",
        encoding="utf-8",
    )
    gw_q_studies = tmp_path / "gw_q_studies.tsv"
    gw_q_studies.write_text(
        "STUDY ACCESSION\tDISEASE/TRAIT\tPUBMEDID\n"
        'GCST90001234\t"unclosed quote trait\t35000000\n'
        "GCST90001235\tok trait\t35000001\n",
        encoding="utf-8",
    )
    gw_q_st_sum = build_gwas_catalog_tables(
        gw_q_assoc, tmp_path / "gw_q_st_out", upstream_release="gwas_catalog@2026-12-08", studies_tsv=gw_q_studies
    )
    assert gw_q_st_sum["rows"]["variant_assertions"] == 2

    eg_q = tmp_path / "Liver_q.v10.eGenes.txt"
    eg_q.write_text(
        "gene_id\tgene_name\tvariant_id\tpval_nominal\tslope\tpval_beta\tqval\n"
        'ENSG00000103197.4\t"TSC2\tchr1_10_A_G_b38\t1e-12\t0.4\t1e-10\t1e-8\n'
        "ENSG00000165699.4\tTSC1\tchr1_20_C_T_b38\t1e-12\t0.4\t1e-10\t1e-8\n",
        encoding="utf-8",
    )
    gx_q_sum = build_gtex_eqtl_tables(
        tmp_path / "gx_q_out", upstream_release="gtex_v10_eqtl@2024-11", egenes_files=[eg_q], tissue_override="Liver"
    )
    assert gx_q_sum["rows"]["backbone_assertions"] == 2

    cw_q = tmp_path / "cw_quote.tsv"
    cw_q.write_text(
        "bto_id\ttarget_id\ttarget_name\tprovenance\n"
        'BTO:0000759\tUBERON:0002107\t"liver\tmanual_q\n'
        "BTO:0000575\tCL:0000182\thepatocyte\tmanual_ok\n",
        encoding="utf-8",
    )
    cw_q_res = BtoCrosswalk.from_files(bto_obo=bto_obo, crosswalk_tsv=cw_q)
    assert cw_q_res.resolve("BTO:0000575").target_id == "CL:0000182"  # type: ignore[union-attr]

    # F8: go_obo hashed in COMPARTMENTS, tissue_crosswalk_tsv hashed in GTEx, and multi-SNP GWAS refusal even with SNP_ID_CURRENT
    go_obo_b = tmp_path / "go_basic_b.obo"
    go_obo_b.write_text(go_obo.read_text(encoding="utf-8") + "\n! extra comment for hash\n", encoding="utf-8")
    jc_go_1 = build_jensen_compartments_tables(
        tmp_path / "jc_go_1", upstream_release="jensen_compartments@2026-11-27", knowledge_tsv=jc_in, ensp_tsv=ensp_tsv, go_obo=go_obo
    )
    jc_go_2 = build_jensen_compartments_tables(
        tmp_path / "jc_go_2", upstream_release="jensen_compartments@2026-11-27", knowledge_tsv=jc_in, ensp_tsv=ensp_tsv, go_obo=go_obo_b
    )
    assert any(f["role"] == "go_obo" for f in jc_go_1["input_files"])
    assert jc_go_1["input_sha256"] != jc_go_2["input_sha256"]

    tc_a = tmp_path / "gtex_tc_a.tsv"
    tc_b = tmp_path / "gtex_tc_b.tsv"
    tc_a.write_text("tissue\tbiosample_id\tbiosample_name\tbiosample_type\nLiver\tUBERON:0002107\tliver\ttissue\n", encoding="utf-8")
    tc_b.write_text("tissue\tbiosample_id\tbiosample_name\tbiosample_type\nLiver\tUBERON:0002107\tliver\ttissue\nLung\tUBERON:0002048\tlung\ttissue\n", encoding="utf-8")
    gx_tc_1 = build_gtex_eqtl_tables(
        tmp_path / "gx_tc_1", upstream_release="gtex_v10_eqtl@2024-11", egenes_files=[eg_ok], tissue_crosswalk_tsv=tc_a
    )
    gx_tc_2 = build_gtex_eqtl_tables(
        tmp_path / "gx_tc_2", upstream_release="gtex_v10_eqtl@2024-11", egenes_files=[eg_ok], tissue_crosswalk_tsv=tc_b
    )
    assert any(f["role"] == "tissue_crosswalk_tsv" for f in gx_tc_1["input_files"])
    assert gx_tc_1["input_sha256"] != gx_tc_2["input_sha256"]

    gw_multi = tmp_path / "gw_multi_cur.tsv"
    gw_multi.write_text(
        "DATE\tPUBMEDID\tDISEASE/TRAIT\tCHR_ID\tCHR_POS\tMAPPED_GENE\tSNP_GENE_IDS\tSNPS\tSNP_ID_CURRENT\t"
        "STRONGEST SNP-RISK ALLELE\tP-VALUE\tOR or BETA\t95% CI (TEXT)\tMAPPED_TRAIT\tMAPPED_TRAIT_URI\tSTUDY ACCESSION\n"
        "2025-01-10\t35000000\tt\t1\t100\tTSC2\tENSG00000103197\trs1 x rs2\t1\trs1-A\t1E-10\t0.4\t\tt\thttp://purl.obolibrary.org/obo/MONDO_0001734\tGCST90001234\n"
        "2025-01-10\t35000001\tt\t1\t200\tTSC2\tENSG00000103197\trs10; rs11\t10\trs10-G\t1E-10\t0.4\t\tt\thttp://purl.obolibrary.org/obo/MONDO_0001734\tGCST90001235\n",
        encoding="utf-8",
    )
    gw_multi_sum = build_gwas_catalog_tables(gw_multi, tmp_path / "gw_multi_out", upstream_release="gwas_catalog@2026-12-08")
    assert gw_multi_sum["rows"]["variant_assertions"] == 0
    assert any(
        e["reason"] == "multi-SNP haplotype or interaction without single canonical variant ID" and e["count"] == 2
        for e in gw_multi_sum["exclusions"]
    )

