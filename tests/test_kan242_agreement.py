"""KAN-242: per-contributor agreement counts from receipts."""

from __future__ import annotations

import copy
import math
from pathlib import Path
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from a4b.data_tables import (  # noqa: E402
    AGREEMENT_MIN_CHECKS,
    DATA_SCHEMA_VERSION,
    DataTableError,
    contributor_agreement,
    ingest_table,
)

FEATURES = {f"GENE{i}": f"MGI:{i:07d}" for i in range(1, 20)}
PMCID = "PMC9876543"
OWNER = ("owner-data", 2002)


def _spec(table_id: str) -> dict[str, Any]:
    return {
        "table_id": table_id,
        "context_id": "CTX_DEMO",
        "experiment_id": "EXP_DEMO_01",
        "taxon": "NCBITaxon:10090",
        "feature_namespace": "gene_symbol",
        "source": {
            "kind": "pmc_supplement",
            "source_uri": "https://pmc.ncbi.nlm.nih.gov/articles/instance/9876543/bin/TableS1.tsv",
            "supplement_filename": "TableS1.tsv",
            "repository": None,
            "accession": None,
            "listed_in_section": None,
            "archive_member": None,
            "sheet": None,
            "cell_range": None,
            "encoding": "utf-8",
            "decimal_separator": ".",
        },
        "columns": {
            "feature": "gene",
            "effect_metric": "log2FC",
            "effect_value": "log2FoldChange",
            "se": "lfcSE",
            "p_value": "pvalue",
            "p_adjust": "padj",
            "author_hit_flag": None,
        },
        "row_filters": {"drop_blank_feature": True, "duplicate_feature_policy": "error"},
        "low_mapping_reason": None,
    }


def _table(tmp_path: Path, table_id: str) -> dict[str, Any]:
    tsv = tmp_path / f"{table_id}.tsv"
    tsv.write_text("gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1.5\t0.2\t1e-5\t1e-4\n", encoding="utf-8")
    return ingest_table(_spec(table_id), tsv, feature_map=FEATURES)


from conftest import write_data_entry


def _write_data(
    root: Path, tables: list[dict[str, Any]], owner: tuple[str, int] = OWNER, paper_id: str = PMCID
) -> Path:
    pdir = root / paper_id[:6] / paper_id
    write_data_entry(pdir, tables, paper_id=paper_id, contributor=owner[0], contributor_id=owner[1])
    return pdir


def _row(tbl: dict[str, Any], kind: str) -> dict[str, Any]:
    fp = tbl["output_fingerprint"]
    row: dict[str, Any] = {
        "table_id": tbl["table_id"],
        "upstream_status": "matched",
        "status": "match",
        "input_sha256": tbl["input"]["sha256"],
        "output_sha256": fp["sha256"],
        "claim_evidence_sha256": fp["claim_evidence_sha256"],
        "top_unclaimed_sha256": fp["top_unclaimed_sha256"],
    }
    if kind == "disagree":
        row["status"] = "mismatch"
        row["output_sha256"] = "1" * 64
    elif kind == "other_input":
        row["input_sha256"] = "2" * 64
        row["output_sha256"] = "1" * 64
    elif kind == "changed":
        row["upstream_status"] = row["status"] = "upstream_file_changed"
    elif kind == "unavailable":
        row.update(
            upstream_status="upstream_file_unavailable",
            status="upstream_file_unavailable",
            input_sha256=None,
            output_sha256=None,
            claim_evidence_sha256=None,
            top_unclaimed_sha256=None,
        )
    return row


def _write_receipt(pdir: Path, login: str, uid: int, rows: list[dict[str, Any]]) -> Path:
    doc = {
        "data_schema_version": DATA_SCHEMA_VERSION,
        "paper_id": pdir.name,
        "a4b_version": "0.1.0",
        "registry_version": "2026-12-01",
        "provenance": {
            "contributor": login,
            "contributor_id": uid,
            "agent": "test-agent",
            "model": "test-model",
            "reproduced_at": "2026-12-06T10:00:00Z",
        },
        "tables": rows,
    }
    out = pdir / "reproductions" / f"{login}.yaml"
    out.parent.mkdir(exist_ok=True)
    out.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return out


def _counts(res: dict[int, dict[str, Any]], uid: int = OWNER[1]) -> tuple[int, int, int, int]:
    e = res[uid]
    assert e["checked"] == e["agreed"] + e["disagreed"] + e["not_comparable"]
    return e["checked"], e["agreed"], e["disagreed"], e["not_comparable"]


def test_min_checks_constant() -> None:
    assert AGREEMENT_MIN_CHECKS == 3


def test_agree_and_disagree(tmp_path: Path) -> None:
    t = _table(tmp_path, "T1")
    pdir = _write_data(tmp_path / "papers", [t])
    _write_receipt(pdir, "check-a", 3001, [_row(t, "agree")])
    _write_receipt(pdir, "check-b", 3002, [_row(t, "disagree")])
    res = contributor_agreement(tmp_path / "papers")
    assert res[OWNER[1]]["login"] == OWNER[0]
    assert _counts(res) == (2, 1, 1, 0)


@pytest.mark.parametrize("kind", ["other_input", "changed", "unavailable"])
def test_not_comparable(tmp_path: Path, kind: str) -> None:
    t = _table(tmp_path, "T1")
    pdir = _write_data(tmp_path / "papers", [t])
    _write_receipt(pdir, "check-a", 3001, [_row(t, kind)])
    assert _counts(contributor_agreement(tmp_path / "papers")) == (1, 0, 0, 1)


def test_two_tables_and_two_checkers(tmp_path: Path) -> None:
    t1, t2 = _table(tmp_path, "T1"), _table(tmp_path, "T2")
    pdir = _write_data(tmp_path / "papers", [t1, t2])
    _write_receipt(pdir, "check-a", 3001, [_row(t1, "agree"), _row(t2, "disagree")])
    _write_receipt(pdir, "check-b", 3002, [_row(t1, "agree")])
    assert _counts(contributor_agreement(tmp_path / "papers")) == (3, 2, 1, 0)


def test_contributor_without_receipts_has_zeros(tmp_path: Path) -> None:
    t = _table(tmp_path, "T1")
    _write_data(tmp_path / "papers", [t])
    assert _counts(contributor_agreement(tmp_path / "papers")) == (0, 0, 0, 0)


def test_self_written_receipt_fails_loudly(tmp_path: Path) -> None:
    t = _table(tmp_path, "T1")
    pdir = _write_data(tmp_path / "papers", [t])
    _write_receipt(pdir, OWNER[0], OWNER[1], [_row(t, "agree")])
    with pytest.raises(DataTableError, match="self-reproduction"):
        contributor_agreement(tmp_path / "papers")


def test_malformed_receipt_fails_loudly(tmp_path: Path) -> None:
    t = _table(tmp_path, "T1")
    pdir = _write_data(tmp_path / "papers", [t])
    (pdir / "reproductions").mkdir()
    (pdir / "reproductions" / "check-a.yaml").write_text("tables: [unclosed\n", encoding="utf-8")
    with pytest.raises(DataTableError, match="check-a.yaml"):
        contributor_agreement(tmp_path / "papers")


def test_schema_invalid_receipt_and_data_fail_loudly(tmp_path: Path) -> None:
    t = _table(tmp_path, "T1")
    pdir = _write_data(tmp_path / "papers", [t])
    (pdir / "reproductions").mkdir()
    (pdir / "reproductions" / "check-a.yaml").write_text("paper_id: PMC1\n", encoding="utf-8")
    with pytest.raises(DataTableError, match="check-a.yaml"):
        contributor_agreement(tmp_path / "papers")
    (pdir / "reproductions" / "check-a.yaml").unlink()
    (pdir / "data.yaml").write_text("paper_id: PMC1\n", encoding="utf-8")
    with pytest.raises(DataTableError, match="data.yaml"):
        contributor_agreement(tmp_path / "papers")


def _folder_with_receipt(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    t = _table(tmp_path, "T1")
    pdir = _write_data(tmp_path / "papers", [t])
    _write_receipt(pdir, "check-a", 3001, [_row(t, "agree")])
    return pdir, t


def _rewrite_receipt(pdir: Path, edit: Any) -> None:
    path = pdir / "reproductions" / "check-a.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    edit(doc)
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def _other_paper(doc: dict[str, Any]) -> None:
    doc["paper_id"] = "PMC1111111"


def _unknown_table(doc: dict[str, Any]) -> None:
    doc["tables"][0]["table_id"] = "NOPE"


def _repeated_table(doc: dict[str, Any]) -> None:
    doc["tables"].append(dict(doc["tables"][0]))


def _login_mismatch(doc: dict[str, Any]) -> None:
    doc["provenance"]["contributor"] = "someone-else"


@pytest.mark.parametrize("edit", [_other_paper, _unknown_table, _repeated_table, _login_mismatch])
def test_receipt_the_check_refuses_fails_loudly(tmp_path: Path, edit: Any) -> None:
    pdir, _ = _folder_with_receipt(tmp_path)
    _rewrite_receipt(pdir, edit)
    with pytest.raises(DataTableError, match=pdir.name):
        contributor_agreement(tmp_path / "papers")


def test_yml_receipt_and_second_file_for_one_checker_fail_loudly(tmp_path: Path) -> None:
    pdir, _ = _folder_with_receipt(tmp_path)
    src = pdir / "reproductions" / "check-a.yaml"
    (pdir / "reproductions" / "check-b.yml").write_bytes(src.read_bytes())
    with pytest.raises(DataTableError, match=pdir.name):
        contributor_agreement(tmp_path / "papers")
    (pdir / "reproductions" / "check-b.yml").unlink()
    _rewrite_receipt(pdir, lambda d: None)
    (pdir / "reproductions" / "check-c.yaml").write_bytes(src.read_bytes())
    with pytest.raises(DataTableError, match=pdir.name):
        contributor_agreement(tmp_path / "papers")


def test_data_with_repeated_table_or_other_paper_id_fails_loudly(tmp_path: Path) -> None:
    t = _table(tmp_path, "T1")
    pdir = _write_data(tmp_path / "papers", [t, copy.deepcopy(t)])
    with pytest.raises(DataTableError, match="Duplicate table_id"):
        contributor_agreement(tmp_path / "papers")
    doc = yaml.safe_load((pdir / "data.yaml").read_text(encoding="utf-8"))
    doc["tables"] = [t]
    doc["paper_id"] = "PMC1111111"
    (pdir / "data.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(DataTableError, match="does not match folder name"):
        contributor_agreement(tmp_path / "papers")


def test_unreadable_folder_is_wrapped_with_its_path(tmp_path: Path) -> None:
    t = _table(tmp_path, "T1")
    pdir = _write_data(tmp_path / "papers", [t])
    real = pdir / "data.real"
    (pdir / "data.yaml").rename(real)
    (pdir / "data.yaml").symlink_to(real)
    with pytest.raises(DataTableError, match=pdir.name):
        contributor_agreement(tmp_path / "papers")


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 10**400])
def test_non_finite_data_values_are_refused(tmp_path: Path, bad: Any) -> None:
    from a4b.data_tables import check_data_entry

    t = _table(tmp_path, "T1")
    section = "claim_evidence" if t["claim_evidence"] else "top_unclaimed"
    t[section][0]["effect_value"] = bad
    pdir = _write_data(tmp_path / "papers", [t])
    res = check_data_entry(pdir)
    assert res["passed"] is False
    expected = "integer longer than 64 characters" if isinstance(bad, int) else "not a finite number"
    assert any(expected in e for e in res["errors"]), res["errors"]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), 10**400])
def test_non_finite_mapping_rate_is_refused(tmp_path: Path, bad: Any) -> None:
    from a4b.data_tables import check_data_entry

    t = _table(tmp_path, "T1")
    t["output_fingerprint"]["mapping_rate"] = bad
    pdir = _write_data(tmp_path / "papers", [t])
    res = check_data_entry(pdir)
    assert res["passed"] is False
    assert res["errors"]
    if isinstance(bad, float) and math.isnan(bad):
        assert any("output_fingerprint.mapping_rate" in e and "not a finite number" in e for e in res["errors"]), res["errors"]
    with pytest.raises(DataTableError):
        contributor_agreement(tmp_path / "papers")
