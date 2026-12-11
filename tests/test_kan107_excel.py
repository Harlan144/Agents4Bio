"""KAN-107: sdk.read_excel reads one named sheet and cell range of a pinned workbook, values only."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import shutil
import sys
import zipfile

import openpyxl
import pandas as pd
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import sdk
from a4b.ast_guard import lint_adapter_ast
from a4b.checker import check_dataset_dir

DEMO = REPO_ROOT / "examples" / "datasets" / "GSE_DEMO_01"
SHEET = "Source Data"


SHEET1_XML = "xl/worksheets/sheet1.xml"


def _rewrite_sheet_xml(path: Path, sheet_xml: str, pattern: str, replacement: str) -> None:
    """Replace the one match of `pattern` in a worksheet part of a saved workbook, as a stand-in for a file saved
    by Excel. Patterns allow both `<v></v>` and `<v />`, since openpyxl writes either depending on whether lxml
    is installed. Raises unless the pattern matches exactly once."""
    with zipfile.ZipFile(path) as zin:
        parts = [(info, zin.read(info.filename)) for info in zin.infolist()]
    xml = dict((info.filename, data) for info, data in parts)[sheet_xml].decode("utf-8")
    new_xml, n = re.subn(pattern, replacement, xml)
    if n != 1:
        raise AssertionError(f"Fixture rewrite matched {n} times, expected 1: {pattern!r} in {sheet_xml}")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zout:
        for info, data in parts:
            zout.writestr(info, new_xml.encode("utf-8") if info.filename == sheet_xml else data)


def _write_workbook(path: Path, cache_formula: bool = True) -> None:
    """Sheet 'Source Data' holds two blocks (A2:C4 and E2:G4, the second with a formula in G3);
    sheet 'Counts' holds one table from A1."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = SHEET
    ws["A1"] = "Fig. 1a"
    for r, row in enumerate([["gene", "ctrl", "treated"], ["Atf4", 1.5, 2.5], ["Asns", 3, 4]], start=2):
        for c, v in enumerate(row, start=1):
            ws.cell(r, c, v)
    ws["E1"] = "Fig. 1b"
    for r, row in enumerate([["mouse", "weight", "double"], ["m1", 20.5, "=F3*2"], ["m2", 19, 38]], start=2):
        for c, v in enumerate(row, start=5):
            ws.cell(r, c, v)
    counts = wb.create_sheet("Counts")
    for row in [["gene", "s1", "s2"], ["Atf4", 10, 12], ["Asns", 7, None]]:
        counts.append(row)
    wb.save(path)
    if cache_formula:
        _rewrite_sheet_xml(path, SHEET1_XML, r'(<c r="G3"><f>F3\*2</f>)<v\s*(?:/>|></v>)', r"\1<v>41</v>")


@pytest.fixture()
def book(tmp_path: Path) -> Path:
    d = tmp_path / "input"
    d.mkdir()
    _write_workbook(d / "book.xlsx")
    return d


def test_reads_named_range_of_one_block(book: Path) -> None:
    df = sdk.read_excel(str(book), "book.xlsx", SHEET, "A2:C4")
    assert df.to_dict(orient="list") == {"gene": ["Atf4", "Asns"], "ctrl": [1.5, 3.0], "treated": [2.5, 4.0]}


def test_formula_cell_returns_stored_value(book: Path) -> None:
    df = sdk.read_excel(str(book), "book.xlsx", SHEET, "E2:G4")
    assert df["double"].tolist() == [41, 38]


def test_fixture_rewrite_that_matches_nothing_fails(book: Path) -> None:
    with pytest.raises(AssertionError, match="matched 0 times"):
        _rewrite_sheet_xml(book / "book.xlsx", SHEET1_XML, r'<c r="Z9">', "")


def test_formula_cell_without_stored_value_fails(tmp_path: Path) -> None:
    _write_workbook(tmp_path / "book.xlsx", cache_formula=False)
    with pytest.raises(ValueError, match="Formula cell G3 .* has no stored value"):
        sdk.read_excel(str(tmp_path), "book.xlsx", SHEET, "E2:G4")
    assert sdk.read_excel(str(tmp_path), "book.xlsx", SHEET, "A2:C4").shape == (2, 3)


def test_formula_with_stored_empty_text_reads_as_blank(book: Path) -> None:
    _rewrite_sheet_xml(book / "book.xlsx", SHEET1_XML, r'<c r="G3">(<f>F3\*2</f>)<v>41</v>', r'<c r="G3" t="str">\1<v></v>')
    df = sdk.read_excel(str(book), "book.xlsx", SHEET, "E2:G4")
    assert df["double"].isna().tolist() == [True, False]


def test_range_without_values_fails(book: Path) -> None:
    with pytest.raises(ValueError, match="cell_range 'D1:D4' of sheet 'Source Data' holds no values"):
        sdk.read_excel(str(book), "book.xlsx", SHEET, "D1:D4")


def test_whole_second_sheet_without_range(book: Path) -> None:
    df = sdk.read_excel(str(book), "book.xlsx", "Counts")
    assert list(df.columns) == ["gene", "s1", "s2"]
    assert df["s1"].tolist() == [10, 7]
    assert df["s2"].tolist()[0] == 12
    assert df["s2"].isna().tolist() == [False, True]


def test_missing_sheet_fails(book: Path) -> None:
    with pytest.raises(KeyError, match="Sheet 'Fig 2' not found in book.xlsx; worksheets: \\['Source Data', 'Counts'\\]"):
        sdk.read_excel(str(book), "book.xlsx", "Fig 2", "A1:B2")


@pytest.mark.parametrize("cell_range", ["B3", "A:C", "3:4", "b2:c4", "A0:C4", "A2-C4", "A2:C4 ", "A2:C4\n", "", 5])
def test_malformed_range_fails(book: Path, cell_range: object) -> None:
    with pytest.raises(ValueError, match="cell_range must be two cells such as 'B3:H20'"):
        sdk.read_excel(str(book), "book.xlsx", SHEET, cell_range)


def test_reversed_range_fails(book: Path) -> None:
    with pytest.raises(ValueError, match="must give the top-left cell first"):
        sdk.read_excel(str(book), "book.xlsx", SHEET, "C4:A2")


@pytest.mark.parametrize("cell_range", ["A2:H4", "A2:C5", "Z1:Z2", "A2:XFD1048576"])
def test_range_beyond_used_area_fails(book: Path, cell_range: str) -> None:
    with pytest.raises(ValueError, match=re.escape(f"cell_range '{cell_range}' extends beyond the used area A1:G4")):
        sdk.read_excel(str(book), "book.xlsx", SHEET, cell_range)


def test_used_area_ignores_wrong_or_missing_dimension_tag(book: Path) -> None:
    path = book / "book.xlsx"
    _rewrite_sheet_xml(path, SHEET1_XML, r'<dimension ref="A1:G4"\s*/>', '<dimension ref="A1:A1"/>')
    assert sdk.read_excel(str(book), "book.xlsx", SHEET, "E2:G4")["double"].tolist() == [41, 38]
    _rewrite_sheet_xml(path, SHEET1_XML, r'<dimension ref="A1:A1"/>', "")
    assert sdk.read_excel(str(book), "book.xlsx", SHEET, "A2:C4").shape == (2, 3)
    with pytest.raises(ValueError, match="beyond the used area A1:G4"):
        sdk.read_excel(str(book), "book.xlsx", SHEET, "A2:C9")


def test_blank_header_is_unnamed_and_duplicate_header_fails(book: Path) -> None:
    df = sdk.read_excel(str(book), "book.xlsx", SHEET, "D2:E4")
    assert list(df.columns) == ["Unnamed: 0", "mouse"]
    wb = openpyxl.Workbook()
    for row in [["gene", "value", "value"], ["Atf4", 1, 2]]:
        wb.active.append(row)
    wb.save(book / "dup.xlsx")
    with pytest.raises(ValueError, match="Duplicate column names \\['value'\\]"):
        sdk.read_excel(str(book), "dup.xlsx", "Sheet")


def test_path_outside_input_dir_is_refused(book: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.xlsx"
    _write_workbook(outside)
    (book / "link.xlsx").symlink_to(outside)
    for name in ["../outside.xlsx", str(outside), "link.xlsx"]:
        with pytest.raises(PermissionError):
            sdk.read_excel(str(book), name, SHEET, "A2:C4")


# --- Raw mode: header=False returns the block's cells as stored, labelled by Excel coordinates ---


def _write_two_row_header_block(path: Path) -> None:
    """Sheet 'Figure 1' holds a title in A1 and, in B3:F6, groups over repeated mouse numbers (the Akt 'Figure 1' shape)."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Figure 1"
    ws["A1"] = "Figure 1c"
    rows = [
        ["Day", "Oil", None, "Tam", None],
        ["Mouse", "#1", "#2", "#1", "#2"],
        [0, 100, 100, 100, 100],
        [1, 99.1, 100.0, 101.7, 98.0],
    ]
    for r, row in enumerate(rows, start=3):
        for c, v in enumerate(row, start=2):
            ws.cell(r, c, v)
    wb.save(path)


def test_two_row_header_block_is_read_raw_and_reshaped(tmp_path: Path) -> None:
    _write_two_row_header_block(tmp_path / "fig.xlsx")
    with pytest.raises(ValueError, match="Duplicate column names \\['#1', '#2'\\]"):
        sdk.read_excel(str(tmp_path), "fig.xlsx", "Figure 1", "B4:F6")

    raw = sdk.read_excel(str(tmp_path), "fig.xlsx", "Figure 1", "B3:F6", header=False)
    assert raw.shape == (4, 5)
    assert raw.loc[4, "C"] == "#1" and raw.loc[3, "E"] == "Tam" and raw.loc[6, "E"] == 101.7

    group = raw.loc[3, "C":"F"].ffill()
    mouse = raw.loc[4, "C":"F"]
    tidy = raw.loc[5:, "B":"F"].melt(id_vars="B", var_name="col", value_name="value").rename(columns={"B": "day"})
    tidy["group"] = tidy["col"].map(group)
    tidy["mouse"] = tidy["col"].map(mouse)
    got = sorted(tidy[["day", "group", "mouse", "value"]].itertuples(index=False, name=None))
    assert got == [
        (0, "Oil", "#1", 100), (0, "Oil", "#2", 100), (0, "Tam", "#1", 100), (0, "Tam", "#2", 100),
        (1, "Oil", "#1", 99.1), (1, "Oil", "#2", 100.0), (1, "Tam", "#1", 101.7), (1, "Tam", "#2", 98.0),
    ]


def test_raw_labels_are_excel_coordinates_of_the_range(book: Path) -> None:
    raw = sdk.read_excel(str(book), "book.xlsx", SHEET, "E2:G4", header=False)
    assert list(raw.columns) == ["E", "F", "G"]
    assert list(raw.index) == [2, 3, 4]
    assert raw.loc[2, "G"] == "double" and raw.loc[3, "G"] == 41 and raw.loc[4, "E"] == "m2"


def test_raw_blank_cells_are_none_in_object_columns(book: Path) -> None:
    raw = sdk.read_excel(str(book), "book.xlsx", SHEET, "A1:D2", header=False)
    assert (raw.dtypes == object).all()
    assert raw["B"].tolist() == [None, "ctrl"]
    assert raw["D"].tolist() == [None, None]
    assert raw.loc[1, "A"] == "Fig. 1a"


def test_raw_mode_keeps_the_refusals(book: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="holds no values"):
        sdk.read_excel(str(book), "book.xlsx", SHEET, "D1:D4", header=False)
    with pytest.raises(ValueError, match="beyond the used area"):
        sdk.read_excel(str(book), "book.xlsx", SHEET, "A1:H4", header=False)
    with pytest.raises(ValueError, match="cell_range must be two cells"):
        sdk.read_excel(str(book), "book.xlsx", SHEET, "A:C", header=False)
    with pytest.raises(PermissionError):
        sdk.read_excel(str(book), "../book.xlsx", SHEET, "A1:C4", header=False)
    _write_workbook(tmp_path / "uncached.xlsx", cache_formula=False)
    with pytest.raises(ValueError, match="Formula cell G3 .* has no stored value"):
        sdk.read_excel(str(tmp_path), "uncached.xlsx", SHEET, "E2:G4", header=False)


def test_lint_allows_sdk_read_excel_only() -> None:
    ok = "from a4b import sdk\ndef load_dataset(d):\n    x = sdk.read_excel(d, 'b.xlsx', 'S', 'A1:B2')\n    return x, x\n"
    assert lint_adapter_ast(ok) == []
    direct = "from a4b.sdk import read_excel\ndef load_dataset(d):\n    x = read_excel(d, 'b.xlsx', 'S')\n    return x, x\n"
    assert lint_adapter_ast(direct) == []
    for probe in [
        "import pandas as pd\ndef load_dataset(d):\n    x = pd.read_excel(d)\n    return x, x\n",
        "import openpyxl\ndef load_dataset(d):\n    return None, None\n",
        "from pandas import read_excel\ndef load_dataset(d):\n    return None, None\n",
    ]:
        assert lint_adapter_ast(probe), probe


# --- An adapter that reads a block of a multi-block sheet passes the dataset check ---

ADAPTER = '''from a4b import sdk


def load_dataset(input_dir):
    samples_df = sdk.read_tsv(input_dir, "sample_sheet.tsv")
    counts_raw = sdk.read_excel(input_dir, "source_data.xlsx", "Fig. 2", {range})

    raw_ids = counts_raw["gene_symbol"].where(counts_raw["gene_symbol"].notna(), "").astype(str).str.strip()
    mapping, _ = sdk.map_features(raw_ids, taxon="NCBITaxon:10090")
    counts_raw = counts_raw.copy()
    counts_raw["feature_id"] = raw_ids.map(mapping)
    matrix_df = counts_raw.drop(columns=["gene_symbol"]).set_index("feature_id")

    return samples_df, matrix_df
'''


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


@pytest.fixture()
def excel_dataset(tmp_path: Path) -> tuple[Path, str]:
    """GSE_DEMO_01 with its count table moved into the second block of a workbook sheet."""
    ddir = tmp_path / "GSE_DEMO_01"
    shutil.copytree(DEMO, ddir)
    counts = pd.read_csv(DEMO / "fixtures" / "raw_counts.tsv", sep="\t")
    (ddir / "fixtures" / "raw_counts.tsv").unlink()

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Fig. 2"
    ws["A1"] = "Fig. 2a"
    ws["A2"], ws["B2"], ws["A3"], ws["B3"] = "group", "n", "vehicle", 10
    ws["A6"] = "Fig. 2b"
    rows = [list(counts.columns)] + counts.values.tolist()
    for r, row in enumerate(rows, start=7):
        for c, v in enumerate(row, start=2):
            ws.cell(r, c, v)
    wb.create_sheet("Notes")["A1"] = "not used"
    book = ddir / "fixtures" / "source_data.xlsx"
    wb.save(book)
    end = f"{openpyxl.utils.get_column_letter(1 + len(counts.columns))}{6 + len(rows)}"
    cell_range = f"B7:{end}"

    manifest = yaml.safe_load((ddir / "manifest.yaml").read_text())
    manifest["sources"][1] = {
        "url": "https://example.org/GSE_DEMO_01/source_data.xlsx",
        "local_name": "source_data.xlsx",
        "sha256": _sha256(book),
        "bytes": book.stat().st_size,
        "sheets": [{"sheet": "Fig. 2", "cell_range": cell_range}],
    }
    (ddir / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
    (ddir / "parse.py").write_text(ADAPTER.format(range=repr(cell_range)))
    return ddir, cell_range


@pytest.mark.slow
def test_excel_adapter_passes_dataset_check(excel_dataset: tuple[Path, str]) -> None:
    ddir, _ = excel_dataset
    res_excel, tables = check_dataset_dir(ddir, repo_root=REPO_ROOT, execute_untrusted=True)
    assert res_excel.passed, res_excel.hard_errors
    res_demo, demo_tables = check_dataset_dir(DEMO, repo_root=REPO_ROOT, execute_untrusted=True)
    assert res_demo.passed
    pd.testing.assert_frame_equal(tables[1], demo_tables[1])


def test_pinned_hash_is_the_workbook_itself(excel_dataset: tuple[Path, str]) -> None:
    ddir, _ = excel_dataset
    book = ddir / "fixtures" / "source_data.xlsx"
    manifest = yaml.safe_load((ddir / "manifest.yaml").read_text())
    assert manifest["sources"][1]["sha256"] == _sha256(book)
    book.write_bytes(book.read_bytes() + b"\0")
    res, _ = check_dataset_dir(ddir, repo_root=REPO_ROOT, execute_untrusted=False)
    assert any("SHA256 mismatch on source_data.xlsx" in e for e in res.hard_errors), res.hard_errors


@pytest.mark.parametrize(
    "call, expected",
    [
        ('sdk.read_excel(input_dir, "source_data.xlsx", "Fig. 2", "A1:B3")', "is not declared under that source's 'sheets'"),
        ('sdk.read_excel(input_dir, "source_data.xlsx", "Notes", {range})', "is not declared under that source's 'sheets'"),
        ('sdk.read_excel(input_dir, "source_data.xlsx", "Fig. 2")', "is not declared under that source's 'sheets'"),
        ('sdk.read_excel(input_dir, "source_data.xlsx", "Fig." + " 2", {range})', "sheet must be a string literal"),
        ('sdk.read_excel(input_dir, "source_data.xlsx", sheet="Fig. 2", cell_range=RANGE)', "cell_range must be a string literal"),
        ('sdk.read_excel(*[input_dir, "source_data.xlsx", "Fig. 2", {range}])', "without * or **"),
        ('sdk.read_excel(input_dir, "source_data.xlsx", "Fig. 2", {range}, header=RAW)', "header must be the literal True or False"),
        ('sdk.read_excel(input_dir, "source_data.xlsx", "Fig. 2", {range}, 0)', "header must be the literal True or False"),
    ],
)
def test_excel_read_must_match_manifest(excel_dataset: tuple[Path, str], call: str, expected: str) -> None:
    ddir, cell_range = excel_dataset
    parse = (ddir / "parse.py").read_text()
    good = f'sdk.read_excel(input_dir, "source_data.xlsx", "Fig. 2", {cell_range!r})'
    assert good in parse
    (ddir / "parse.py").write_text("RANGE = 'B7:U20'\nRAW = False\n" + parse.replace(good, call.format(range=repr(cell_range))))
    res, _ = check_dataset_dir(ddir, repo_root=REPO_ROOT, execute_untrusted=False)
    assert any(e.startswith("ADAPTER_INPUT:") and expected in e for e in res.hard_errors), res.hard_errors


@pytest.mark.parametrize("header", [", header=False", ", False", ", header=True"])
def test_excel_read_accepts_literal_header(excel_dataset: tuple[Path, str], header: str) -> None:
    ddir, cell_range = excel_dataset
    parse = (ddir / "parse.py").read_text()
    good = f'sdk.read_excel(input_dir, "source_data.xlsx", "Fig. 2", {cell_range!r})'
    assert good in parse
    (ddir / "parse.py").write_text(parse.replace(good, good[:-1] + header + ")"))
    res, _ = check_dataset_dir(ddir, repo_root=REPO_ROOT, execute_untrusted=False)
    assert res.passed, res.hard_errors


def test_excel_reader_cannot_be_aliased_past_the_check(excel_dataset: tuple[Path, str]) -> None:
    ddir, _ = excel_dataset
    parse = (ddir / "parse.py").read_text()
    parse = parse.replace("from a4b import sdk\n", "from a4b import sdk\nfrom a4b.sdk import read_excel as rx\n")
    parse = parse.replace("    samples_df = ", "    reader = sdk.read_excel\n    other = rx\n    samples_df = ")
    (ddir / "parse.py").write_text(parse)
    res, _ = check_dataset_dir(ddir, repo_root=REPO_ROOT, execute_untrusted=False)
    aliased = [e for e in res.hard_errors if "may only be called directly" in e]
    assert len(aliased) == 2, res.hard_errors


def test_manifest_cell_range_must_be_well_formed(excel_dataset: tuple[Path, str]) -> None:
    ddir, _ = excel_dataset
    manifest = yaml.safe_load((ddir / "manifest.yaml").read_text())
    manifest["sources"][1]["sheets"] = [{"sheet": "Fig. 2", "cell_range": "B7"}, {"sheet": "Notes", "range": "A1:A2"}]
    (ddir / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
    res, _ = check_dataset_dir(ddir, repo_root=REPO_ROOT, execute_untrusted=False)
    errs = " | ".join(res.hard_errors)
    assert "sheets[0].cell_range: string 'B7' does not match pattern" in errs
    assert "sheets[1]: disallowed additional properties ['range']" in errs
