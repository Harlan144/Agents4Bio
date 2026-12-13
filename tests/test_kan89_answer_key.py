"""KAN-89: Offline curated-database answer-key comparison (SIGNOR TSV vs Format 0.4 entries)."""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.answer_key import (  # noqa: E402
    SIGNOR_ATTRIBUTION,
    AnswerKeyError,
    compare_entry_with_signor,
    load_format_04_entry,
    parse_signor_tsv,
    render_comparison,
)
from scripts import compare_curated_answer_key  # noqa: E402

SIGNOR_HEADER = (
    "ENTITYA\tTYPEA\tIDA\tDATABASEA\tENTITYB\tTYPEB\tIDB\tDATABASEB\t"
    "EFFECT\tMECHANISM\tRESIDUE\tSEQUENCE\tTAX_ID\tCELL_DATA\tTISSUE_DATA\t"
    "MODULATOR_COMPLEX\tTARGET_COMPLEX\tMODIFICATIONA\tMODASEQ\tMODIFICATIONB\tMODBSEQ\t"
    "PMID\tDIRECT\tNOTES\tANNOTATOR\tSENTENCE\tSIGNOR_ID"
)


def _signor_row(
    *,
    entity_a: str,
    type_a: str = "protein",
    id_a: str,
    db_a: str = "UNIPROT",
    entity_b: str,
    type_b: str = "protein",
    id_b: str,
    db_b: str = "UNIPROT",
    effect: str = "up-regulates activity",
    mechanism: str = "phosphorylation",
    residue: str = "",
    tax_id: str = "9606",
    pmid: str = "99990001",
    direct: str = "t",
    signor_id: str = "SIGNOR-900001",
) -> str:
    cols = [
        entity_a, type_a, id_a, db_a,
        entity_b, type_b, id_b, db_b,
        effect, mechanism, residue, "", tax_id, "", "",
        "", "", "", "", "", "",
        pmid, direct, "", "curator", "Synthetic interaction quote.", signor_id,
    ]
    return "\t".join(cols)


def _write_signor_tsv(path: Path, row_lines: list[str], *, header: str = SIGNOR_HEADER) -> Path:
    path.write_text(header + "\n" + "\n".join(row_lines) + "\n", encoding="utf-8")
    return path


def _write_format_04_entry(
    entry_dir: Path,
    *,
    paper_id: str = "PMC0000901",
    pmid: str | None = "99990001",
    claims: list[dict[str, object]],
    schema_version: str = "0.4",
    claims_paper_id: str | None = None,
) -> Path:
    entry_dir.mkdir(parents=True, exist_ok=True)
    paper_doc: dict[str, object] = {
        "schema_version": schema_version,
        "paper_id": paper_id,
        "pmcid": paper_id,
        "title": "Synthetic signaling test article",
        "year": 2026,
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
    }
    if pmid is not None:
        paper_doc["pmid"] = pmid
    (entry_dir / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    claims_doc = {
        "schema_version": schema_version,
        "paper_id": claims_paper_id if claims_paper_id is not None else paper_id,
        "claims": claims,
    }
    (entry_dir / "claims.yaml").write_text(yaml.safe_dump(claims_doc, sort_keys=False), encoding="utf-8")
    return entry_dir


class _FakeRegistry:
    """Minimal in-memory Registry stub exposing UniProt seed synonyms and one2one orthologs."""

    def __init__(self) -> None:
        self._db = None
        self._seed = {
            "ENSG00000103197": {
                "id": "ENSG00000103197",
                "type": "gene",
                "taxon": "NCBITaxon:9606",
                "name": "TSC2",
                "synonyms": ["UniProt:P49815", "P49815"],
            },
            "ENSG00000165699": {
                "id": "ENSG00000165699",
                "type": "gene",
                "taxon": "NCBITaxon:9606",
                "name": "TSC1",
                "synonyms": ["UniProt:Q92574", "Q92574"],
            },
            "ENSG00000142208": {
                "id": "ENSG00000142208",
                "type": "gene",
                "taxon": "NCBITaxon:9606",
                "name": "AKT1",
                "synonyms": ["UniProt:P31749", "P31749"],
            },
            "ENSG00000187840": {
                "id": "ENSG00000187840",
                "type": "gene",
                "taxon": "NCBITaxon:9606",
                "name": "EIF4EBP1",
                "synonyms": ["UniProt:Q13541", "Q13541"],
            },
            "ENSMUSG00000002496": {
                "id": "ENSMUSG00000002496",
                "type": "gene",
                "taxon": "NCBITaxon:10090",
                "name": "Tsc2",
                "synonyms": [],
            },
        }
        self._orthologs = {
            "ENSMUSG00000002496": [{"target": "ENSG00000103197", "relation_type": "one2one"}],
            "ENSG00000103197": [{"target": "ENSMUSG00000002496", "relation_type": "one2one"}],
        }

    def get(self, term_id: str) -> dict[str, object] | None:
        return self._seed.get(term_id)

    def orthologs_of(self, term_id: str) -> list[dict[str, str]]:
        return self._orthologs.get(term_id, [])


def test_compare_entry_with_signor_recall_and_direction_breakdown(tmp_path: Path) -> None:
    tsv_path = _write_signor_tsv(
        tmp_path / "signor.tsv",
        [
            # 1. Matched via knockout inversion: knockout TSC2 increases EIF4EBP1 -> TSC2 down-regulates EIF4EBP1
            _signor_row(
                entity_a="TSC2", id_a="P49815",
                entity_b="EIF4EBP1", id_b="Q13541",
                effect="down-regulates activity", mechanism="phosphorylation",
                direct="f", signor_id="SIGNOR-1",
            ),
            # 2. Matched undirected complex in reversed order: entry says TSC1 binds TSC2
            _signor_row(
                entity_a="TSC2", id_a="P49815",
                entity_b="TSC1", id_b="Q92574",
                effect="form complex", mechanism="binding",
                direct="t", signor_id="SIGNOR-2",
            ),
            # 3. Direction mismatch: SIGNOR says AKT1 down-regulates TSC2; entry says overexpression increases TSC2
            _signor_row(
                entity_a="AKT1", id_a="P31749",
                entity_b="TSC2", id_b="P49815",
                effect="down-regulates activity", mechanism="phosphorylation",
                direct="t", signor_id="SIGNOR-3",
            ),
            # 4. Curated only (missed by extractor)
            _signor_row(
                entity_a="TSC1", id_a="Q92574",
                entity_b="AKT1", id_b="P31749",
                effect="up-regulates", mechanism="",
                direct="f", signor_id="SIGNOR-4",
            ),
            # 5. Reversed directed edge in entry must NOT match SIGNOR A->B
            _signor_row(
                entity_a="EIF4EBP1", id_a="Q13541",
                entity_b="AKT1", id_b="P31749",
                effect="up-regulates", mechanism="",
                direct="t", signor_id="SIGNOR-5",
            ),
        ],
    )

    claims = [
        {
            "claim_id": "PMC0000901.c01",
            "subject": {"action": "knockout", "entity": {"kind": "gene", "id": "ENSG00000103197", "label": "TSC2"}},
            "predicate": "increases",
            "object": {"kind": "protein", "id": "ENSG00000187840", "label": "p-4EBP1"},
            "direction": "increase",
        },
        {
            "claim_id": "PMC0000901.c02",
            "subject": {"kind": "protein", "id": "ENSG00000165699", "label": "TSC1"},
            "predicate": "binds",
            "object": {"kind": "protein", "id": "ENSG00000103197", "label": "TSC2"},
            "direction": "present",
        },
        {
            "claim_id": "PMC0000901.c03",
            "subject": {"action": "overexpression", "entity": {"kind": "gene", "id": "ENSG00000142208", "label": "AKT1"}},
            "predicate": "increases",
            "object": {"kind": "protein", "id": "ENSG00000103197", "label": "TSC2"},
            "direction": "increase",
        },
        # Reversed direction of SIGNOR-5 (AKT1 -> EIF4EBP1 instead of EIF4EBP1 -> AKT1): stays entry_only
        {
            "claim_id": "PMC0000901.c04",
            "subject": {"action": "overexpression", "entity": {"kind": "gene", "id": "ENSG00000142208", "label": "AKT1"}},
            "predicate": "increases",
            "object": {"kind": "protein", "id": "ENSG00000187840", "label": "EIF4EBP1"},
            "direction": "increase",
        },
        # Legitimate non-SIGNOR phenotype claim: stays entry_only without error
        {
            "claim_id": "PMC0000901.c05",
            "subject": {"action": "knockout", "entity": {"kind": "gene", "id": "ENSG00000103197", "label": "TSC2"}},
            "predicate": "decreases",
            "object": {"kind": "phenotype", "label": "cell size"},
            "direction": "decrease",
        },
        # Excluded non-biological claims
        {
            "claim_id": "PMC0000901.c06",
            "claim_type": "open_question",
            "subject": {"kind": "gene", "id": "ENSG00000103197", "label": "TSC2"},
            "predicate": "increases",
            "object": {"kind": "phenotype", "label": "survival"},
            "direction": "not_stated",
        },
        {
            "claim_id": "PMC0000901.m01",
            "claim_kind": "method_performance",
            "method": {"kind": "other", "label": "Assay X"},
            "task": {"label": "quantification"},
            "comparison_outcome": "better",
        },
    ]

    entry_dir = _write_format_04_entry(tmp_path / "entry", claims=claims)
    res = compare_entry_with_signor(entry_dir, tsv_path, reg=_FakeRegistry())

    assert res["attribution"] == SIGNOR_ATTRIBUTION
    s = res["summary"]
    assert s["curated_total"] == 5
    assert s["entry_total"] == 5
    assert s["excluded_non_biological_claims"] == 2
    assert s["matched"] == 2
    assert s["direction_mismatch"] == 1
    assert s["curated_only_missed"] == 2
    assert s["entry_only"] == 2
    assert s["recall"] == pytest.approx(2 / 5)
    assert s["omission_rate"] == pytest.approx(2 / 5)
    assert s["curated_direction_precision"] == pytest.approx(2 / 3)
    assert {m["signor_id"] for m in res["matched"]} == {"SIGNOR-1", "SIGNOR-2"}
    assert [m["signor_id"] for m in res["direction_mismatch"]] == ["SIGNOR-3"]
    assert res["direction_mismatch"][0]["mismatch_reason"] == "opposite_sign"
    assert [m["signor_id"] for m in res["curated_only_missed"]] == ["SIGNOR-4", "SIGNOR-5"]
    assert [e["claim_id"] for e in res["entry_only"]] == ["PMC0000901.c04", "PMC0000901.c05"]

    rendered = render_comparison(res)
    assert "Recall:                0.4000" in rendered
    assert "CC BY 4.0" in rendered


def test_real_registry_uniprot_and_mouse_ortholog_matching(
    tmp_path: Path, session_reg: object
) -> None:
    """Real Registry resolves human UniProt P49815/Q13541 to mouse one2one ortholog Tsc2 (ENSMUSG00000002496)."""
    tsv_path = _write_signor_tsv(
        tmp_path / "signor_mouse.tsv",
        [
            _signor_row(
                entity_a="TSC2", id_a="P49815",
                entity_b="EIF4EBP1", id_b="Q13541",
                effect="down-regulates activity", mechanism="phosphorylation",
                tax_id="10090", pmid="38107199", direct="f", signor_id="SIGNOR-ORTH-1",
            ),
            _signor_row(
                entity_a="rapamycin", type_a="chemical", id_a="CHEBI:9168", db_a="ChEBI",
                entity_b="EIF4EBP1", id_b="Q13541",
                effect="down-regulates activity", mechanism="chemical inhibition",
                tax_id="9606", pmid="38107199", direct="f", signor_id="SIGNOR-CHEBI-1",
            ),
        ],
    )
    entry_dir = _write_format_04_entry(
        tmp_path / "PMC10724693",
        paper_id="PMC10724693",
        pmid="38107199",
        claims=[
            {
                "claim_id": "PMC10724693.c01",
                "subject": {"action": "knockout", "entity": {"kind": "gene", "id": "ENSMUSG00000002496", "label": "Tsc2"}},
                "predicate": "increases",
                "object": {"kind": "protein", "id": "ENSMUSG00000031490", "label": "p4E-BP"},
                "direction": "increase",
            },
            {
                "claim_id": "PMC10724693.c02",
                "subject": {"action": "treatment", "entity": {"kind": "chemical", "id": "CHEBI:9168", "label": "rapamycin"}},
                "predicate": "decreases",
                "object": {"kind": "protein", "id": "ENSG00000187840", "label": "EIF4EBP1"},
                "direction": "decrease",
            },
        ],
    )
    res = compare_entry_with_signor(entry_dir, tsv_path, reg=session_reg)
    assert res["summary"]["matched"] == 2
    assert res["summary"]["curated_only_missed"] == 0
    assert res["summary"]["recall"] == 1.0


def test_explicit_id_map_and_directness_mismatch(tmp_path: Path) -> None:
    tsv_path = _write_signor_tsv(
        tmp_path / "signor.tsv",
        [
            _signor_row(
                entity_a="AMPK", type_a="complex", id_a="SIGNOR-C15", db_a="SIGNOR",
                entity_b="TSC2", id_b="P49815-1",
                effect="form complex", mechanism="binding",
                direct="f", pmid="99990002", signor_id="SIGNOR-10",
            )
        ],
    )
    entry_dir = _write_format_04_entry(
        tmp_path / "entry",
        pmid="99990002",
        claims=[
            {
                "claim_id": "c1",
                "subject": {"kind": "complex", "label": "AMPK"},
                "predicate": "binds",
                "object": {"kind": "protein", "id": "ENSG00000103197", "label": "TSC2"},
                "direction": "present",
            }
        ],
    )
    id_map = {"AMPK": "SIGNOR-C15", "P49815": "ENSG00000103197"}
    res_loose = compare_entry_with_signor(entry_dir, tsv_path, id_map=id_map, require_direct_match=False)
    assert res_loose["summary"]["matched"] == 1
    assert res_loose["matched"][0]["directness_status"] == "direct_vs_indirect"

    res_strict = compare_entry_with_signor(entry_dir, tsv_path, id_map=id_map, require_direct_match=True)
    assert res_strict["summary"]["matched"] == 0
    assert res_strict["summary"]["direction_mismatch"] == 1
    assert res_strict["direction_mismatch"][0]["mismatch_reason"] == "direct_vs_indirect"


def test_blank_signor_display_name_with_valid_id_is_accepted(tmp_path: Path) -> None:
    tsv_path = _write_signor_tsv(
        tmp_path / "signor_blank_name.tsv",
        [_signor_row(entity_a="", id_a="P0DOX5", entity_b="TARGET", id_b="P49815", pmid="99990003")],
    )
    rows = parse_signor_tsv(tsv_path)
    assert len(rows) == 1
    assert rows[0]["entity_a"]["label"] == "P0DOX5"


def test_filter_by_entry_pmid_on_multi_paper_tsv(tmp_path: Path) -> None:
    tsv_path = _write_signor_tsv(
        tmp_path / "multi.tsv",
        [
            _signor_row(entity_a="TSC2", id_a="P49815", entity_b="EIF4EBP1", id_b="Q13541", pmid="11111111", signor_id="S1"),
            _signor_row(entity_a="TSC1", id_a="Q92574", entity_b="TSC2", id_b="P49815", effect="form complex", pmid="22222222", signor_id="S2"),
        ],
    )
    entry_dir = _write_format_04_entry(
        tmp_path / "entry",
        pmid="22222222",
        claims=[
            {
                "claim_id": "c1",
                "subject": {"kind": "protein", "id": "ENSG00000165699", "label": "TSC1"},
                "predicate": "binds",
                "object": {"kind": "protein", "id": "ENSG00000103197", "label": "TSC2"},
                "direction": "present",
            }
        ],
    )
    with pytest.raises(AnswerKeyError, match="PMID mismatch"):
        compare_entry_with_signor(entry_dir, tsv_path, id_map={"Q92574": "ENSG00000165699", "P49815": "ENSG00000103197"})

    res = compare_entry_with_signor(
        entry_dir,
        tsv_path,
        id_map={"Q92574": "ENSG00000165699", "P49815": "ENSG00000103197"},
        filter_by_entry_pmid=True,
    )
    assert res["summary"]["curated_total"] == 1
    assert res["summary"]["matched"] == 1


def test_fail_loud_on_symlinks_and_non_regular_inputs(tmp_path: Path) -> None:
    real_tsv = _write_signor_tsv(
        tmp_path / "real.tsv",
        [_signor_row(entity_a="A", id_a="P49815", entity_b="B", id_b="Q92574")],
    )
    real_entry = _write_format_04_entry(tmp_path / "real_entry", claims=[])

    # Symlinked TSV
    link_tsv = tmp_path / "link.tsv"
    link_tsv.symlink_to(real_tsv)
    with pytest.raises(AnswerKeyError, match="symlink"):
        parse_signor_tsv(link_tsv)

    # Symlinked entry dir
    link_dir = tmp_path / "link_entry"
    link_dir.symlink_to(real_entry)
    with pytest.raises(AnswerKeyError, match="symlink"):
        load_format_04_entry(link_dir)

    # Symlinked claims.yaml inside real dir
    sym_entry = tmp_path / "sym_claims_entry"
    _write_format_04_entry(sym_entry, claims=[])
    (sym_entry / "claims.yaml").unlink()
    (sym_entry / "claims.yaml").symlink_to(real_entry / "claims.yaml")
    with pytest.raises(AnswerKeyError, match="symlink"):
        load_format_04_entry(sym_entry)

    # Non-regular FIFO file (O_NONBLOCK prevents hanging open)
    fifo_path = tmp_path / "fifo.tsv"
    os.mkfifo(fifo_path)
    with pytest.raises(AnswerKeyError, match="not a regular file"):
        parse_signor_tsv(fifo_path)


def test_fail_loud_on_corrupt_tsv_entry_and_pmid_mismatches(tmp_path: Path) -> None:
    entry_dir = _write_format_04_entry(tmp_path / "entry", pmid="99990001", claims=[])

    # Missing required column
    bad_col_tsv = tmp_path / "bad_col.tsv"
    bad_col_tsv.write_text("ENTITYA\tIDA\nA\tP49815\n", encoding="utf-8")
    with pytest.raises(AnswerKeyError, match="missing required columns"):
        parse_signor_tsv(bad_col_tsv)

    # Truncated data row
    bad_len_tsv = tmp_path / "bad_len.tsv"
    bad_len_tsv.write_text(SIGNOR_HEADER + "\nTSC2\tprotein\tP49815\n", encoding="utf-8")
    with pytest.raises(AnswerKeyError, match="expected .* columns"):
        parse_signor_tsv(bad_len_tsv)

    # Blank IDA
    blank_id_tsv = _write_signor_tsv(
        tmp_path / "blank_id.tsv",
        [_signor_row(entity_a="A", id_a="", entity_b="B", id_b="Q92574")],
    )
    with pytest.raises(AnswerKeyError, match="blank entity ID"):
        parse_signor_tsv(blank_id_tsv)

    # Unsupported EFFECT
    bad_eff_tsv = _write_signor_tsv(
        tmp_path / "bad_eff.tsv",
        [_signor_row(entity_a="A", id_a="P49815", entity_b="B", id_b="Q92574", effect="teleports")],
    )
    with pytest.raises(AnswerKeyError, match="unsupported SIGNOR EFFECT"):
        parse_signor_tsv(bad_eff_tsv)

    # Invalid UTF-8
    bad_utf8 = tmp_path / "bad_utf8.tsv"
    bad_utf8.write_bytes(b"\xff\xfe\x00\x00")
    with pytest.raises(AnswerKeyError, match="invalid UTF-8"):
        parse_signor_tsv(bad_utf8)

    # Caller pmid mismatch against paper.yaml
    good_tsv = _write_signor_tsv(
        tmp_path / "good.tsv",
        [_signor_row(entity_a="A", id_a="P49815", entity_b="B", id_b="Q92574", pmid="99990001")],
    )
    with pytest.raises(AnswerKeyError, match="PMID mismatch"):
        compare_entry_with_signor(entry_dir, good_tsv, pmid="88880000")

    # Missing pmid in both paper.yaml and caller
    no_pmid_entry = _write_format_04_entry(tmp_path / "no_pmid", pmid=None, claims=[])
    with pytest.raises(AnswerKeyError, match="missing pmid"):
        compare_entry_with_signor(no_pmid_entry, good_tsv)

    # Non-0.4 schema_version refused
    v03_entry = _write_format_04_entry(tmp_path / "v03", schema_version="0.3", claims=[])
    with pytest.raises(AnswerKeyError, match="expected schema_version '0.4'"):
        load_format_04_entry(v03_entry)

    # paper_id mismatch refused
    mismatch_entry = _write_format_04_entry(tmp_path / "pid_mismatch", paper_id="PMC1", claims_paper_id="PMC2", claims=[])
    with pytest.raises(AnswerKeyError, match="paper_id mismatch"):
        load_format_04_entry(mismatch_entry)

    # YAML alias refused
    alias_entry = _write_format_04_entry(tmp_path / "alias_entry", claims=[])
    (alias_entry / "claims.yaml").write_text(
        'schema_version: "0.4"\npaper_id: "PMC0000901"\nx: &a\n  k: 1\nclaims: [*a]\n',
        encoding="utf-8",
    )
    with pytest.raises(AnswerKeyError):
        load_format_04_entry(alias_entry)

    # Duplicate YAML mapping keys refused
    dup_yaml_entry = _write_format_04_entry(tmp_path / "dup_yaml_entry", claims=[])
    (dup_yaml_entry / "paper.yaml").write_text(
        'schema_version: "0.4"\npaper_id: "PMC0000901"\npmid: "11111111"\npmid: "22222222"\n',
        encoding="utf-8",
    )
    with pytest.raises(AnswerKeyError, match="duplicate key"):
        load_format_04_entry(dup_yaml_entry)

    # Unhashable YAML mapping key refused
    unhashable_yaml_entry = _write_format_04_entry(tmp_path / "unhashable_yaml_entry", claims=[])
    (unhashable_yaml_entry / "claims.yaml").write_text(
        'schema_version: "0.4"\npaper_id: "PMC0000901"\nclaims: []\n[1, 2]: bad\n',
        encoding="utf-8",
    )
    with pytest.raises(AnswerKeyError, match="unhashable"):
        load_format_04_entry(unhashable_yaml_entry)

    # Non-mapping claim item refused with AnswerKeyError
    nondict_claim_entry = _write_format_04_entry(tmp_path / "nondict_claim_entry", claims=[])
    (nondict_claim_entry / "claims.yaml").write_text(
        'schema_version: "0.4"\npaper_id: "PMC0000901"\nclaims:\n  - "not_a_mapping"\n',
        encoding="utf-8",
    )
    with pytest.raises(AnswerKeyError, match="must be a mapping"):
        compare_entry_with_signor(nondict_claim_entry, good_tsv)

    # NUL byte in TSV refused
    nul_tsv = tmp_path / "nul.tsv"
    nul_tsv.write_bytes((SIGNOR_HEADER + "\n" + _signor_row(entity_a="A", id_a="P49815", entity_b="B", id_b="Q92574") + "\x00\n").encode("utf-8"))
    with pytest.raises(AnswerKeyError, match="NUL byte"):
        parse_signor_tsv(nul_tsv)

    # csv.Error (e.g. field exceeding csv.field_size_limit) converted to AnswerKeyError
    wide_tsv = _write_signor_tsv(
        tmp_path / "wide.tsv",
        [_signor_row(entity_a="A" * 100, id_a="P49815", entity_b="B", id_b="Q92574")],
    )
    old_limit = csv.field_size_limit(64)
    try:
        with pytest.raises(AnswerKeyError, match="malformed TSV"):
            parse_signor_tsv(wide_tsv)
    finally:
        csv.field_size_limit(old_limit)


def test_cli_script_json_and_error_exit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    tsv_path = _write_signor_tsv(
        tmp_path / "signor.tsv",
        [_signor_row(entity_a="TSC1", id_a="Q92574", entity_b="TSC2", id_b="P49815", effect="form complex", pmid="99990005")],
    )
    entry_dir = _write_format_04_entry(
        tmp_path / "entry",
        pmid="99990005",
        claims=[
            {
                "claim_id": "c1",
                "subject": {"kind": "protein", "id": "ENSG00000165699", "label": "TSC1"},
                "predicate": "binds",
                "object": {"kind": "protein", "id": "ENSG00000103197", "label": "TSC2"},
                "direction": "present",
            }
        ],
    )
    id_map_path = tmp_path / "id_map.json"
    id_map_path.write_text(json.dumps({"Q92574": "ENSG00000165699", "P49815": "ENSG00000103197"}), encoding="utf-8")

    rc = compare_curated_answer_key.main(
        ["--entry-dir", str(entry_dir), "--signor-tsv", str(tsv_path), "--id-map", str(id_map_path), "--no-registry", "--json"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["matched"] == 1
    assert payload["summary"]["recall"] == 1.0

    bad_rc = compare_curated_answer_key.main(
        ["--entry-dir", str(entry_dir), "--signor-tsv", str(tsv_path), "--pmid", "00000000", "--no-registry"]
    )
    assert bad_rc == 1
    assert "PMID mismatch" in capsys.readouterr().err

    # Duplicate JSON keys in id_map rejected loudly via CLI
    dup_id_map = tmp_path / "dup_id_map.json"
    dup_id_map.write_text('{"Q92574": "ENSG00000165699", "Q92574": "ENSG99999999999"}', encoding="utf-8")
    dup_rc = compare_curated_answer_key.main(
        ["--entry-dir", str(entry_dir), "--signor-tsv", str(tsv_path), "--id-map", str(dup_id_map), "--no-registry"]
    )
    assert dup_rc == 1
    assert "duplicate JSON key" in capsys.readouterr().err

    # Non-finite JSON constants (NaN / Infinity) in id_map rejected loudly via CLI
    nan_id_map = tmp_path / "nan_id_map.json"
    nan_id_map.write_text('{"Q92574": NaN}', encoding="utf-8")
    nan_rc = compare_curated_answer_key.main(
        ["--entry-dir", str(entry_dir), "--signor-tsv", str(tsv_path), "--id-map", str(nan_id_map), "--no-registry"]
    )
    assert nan_rc == 1
    assert "non-finite JSON constant" in capsys.readouterr().err


def test_unknown_directions_not_counted_as_matched(tmp_path: Path) -> None:
    tsv_path = _write_signor_tsv(
        tmp_path / "signor_unknown.tsv",
        [
            _signor_row(
                entity_a="TSC2", id_a="P49815",
                entity_b="TSC1", id_b="Q92574",
                effect="unknown", mechanism="phosphorylation",
                pmid="99990006", signor_id="SIGNOR-UNK-1",
            )
        ],
    )
    entry_dir = _write_format_04_entry(
        tmp_path / "entry_unknown",
        pmid="99990006",
        claims=[
            {
                "claim_id": "c1",
                "subject": {"kind": "protein", "id": "ENSG00000103197", "label": "TSC2"},
                "predicate": "modifies",
                "object": {"kind": "protein", "id": "ENSG00000165699", "label": "TSC1"},
                "direction": "present",
            }
        ],
    )
    res = compare_entry_with_signor(
        entry_dir,
        tsv_path,
        id_map={"P49815": "ENSG00000103197", "Q92574": "ENSG00000165699"},
    )
    assert res["summary"]["matched"] == 0
    assert res["summary"]["direction_mismatch"] == 1
    assert res["direction_mismatch"][0]["mismatch_reason"] == "unspecified_direction"


def test_bare_numeric_chebi_id_with_chebi_database_normalizes(tmp_path: Path) -> None:
    tsv_path = _write_signor_tsv(
        tmp_path / "signor_chebi_num.tsv",
        [
            _signor_row(
                entity_a="rapamycin", type_a="chemical", id_a="9168", db_a="ChEBI",
                entity_b="TSC1", id_b="Q92574",
                effect="down-regulates activity", mechanism="chemical inhibition",
                pmid="99990007", signor_id="SIGNOR-CHEBI-NUM",
            )
        ],
    )
    entry_dir = _write_format_04_entry(
        tmp_path / "entry_chebi_num",
        pmid="99990007",
        claims=[
            {
                "claim_id": "c1",
                "subject": {"action": "treatment", "entity": {"kind": "chemical", "id": "CHEBI:9168", "label": "rapamycin"}},
                "predicate": "decreases",
                "object": {"kind": "protein", "id": "ENSG00000165699", "label": "TSC1"},
                "direction": "decrease",
            }
        ],
    )
    res = compare_entry_with_signor(
        entry_dir,
        tsv_path,
        id_map={"Q92574": "ENSG00000165699"},
    )
    assert res["summary"]["matched"] == 1
    assert res["summary"]["curated_only_missed"] == 0
