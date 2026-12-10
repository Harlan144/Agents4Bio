"""KAN-123: the Open Targets slice for one disease as assertion, evidence and level tables, with one edges view per
licence layer and a disease query.

The fixture under tests/fixtures/kan123_open_targets_raw holds 100% synthetic API-shaped responses for
MONDO_9999001 (release 26.09). No test touches the network.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.cli import main
from a4b.compiler import EXPRESSION_LABEL, compile_edge_views, disease_query, render_disease_query
from a4b.imports import (
    LAYERS, SCHEMAS, STRICTNESS, build_open_targets_tables, load_licence_table, read_table, validate_table,
)

FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = "MONDO:9999001"
TSC2, TSC1, FKBP1A = "ENSG99900000001", "ENSG99900000002", "ENSG99900000003"
EVEROLIMUS = "CHEMBL9990003"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise RuntimeError("tests must not touch the network")
    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out = tmp_path_factory.mktemp("kan123")
    summary = build_open_targets_tables(FIXTURE, out / "tables")
    views = compile_edge_views(out / "tables", out / "views")
    return out, summary, views


def _view_rows(views_dir: Path, layer: str, table: str = "edges") -> list[dict]:
    conn = sqlite3.connect(views_dir / f"edges_{layer}.sqlite")
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]
    finally:
        conn.close()


def _copy_fixture_with(tmp_path: Path, edit) -> Path:
    raw = tmp_path / "raw"
    shutil.copytree(FIXTURE, raw)
    doc = json.loads((raw / "associations.json").read_text())
    edit(doc)
    data = json.dumps(doc).encode()
    (raw / "associations.json").write_bytes(data)
    manifest = json.loads((raw / "manifest.json").read_text())
    manifest["sha256"]["associations.json"] = hashlib.sha256(data).hexdigest()
    (raw / "manifest.json").write_text(json.dumps(manifest))
    return raw


def test_three_tables_validate_and_count_their_rows(built):
    out, summary, _ = built
    for name in ("assertions", "evidence", "levels"):
        table = read_table(out / "tables" / f"{name}.parquet", name)
        assert table.num_rows == summary["rows"][name] > 0
    assert summary["release"] == "26.09"
    assert summary["disease_id"] == DISEASE
    assert sum(summary["open_targets_overall_rows_by_layer"].values()) == 20


@pytest.mark.parametrize("name", ["assertions", "evidence", "levels"])
def test_missing_column_fails(built, tmp_path, name):
    out, _, _ = built
    table = read_table(out / "tables" / f"{name}.parquet", name)
    pq.write_table(table.drop_columns(["licence_layer"]), tmp_path / "bad.parquet")
    with pytest.raises(ValueError, match="missing column 'licence_layer'"):
        read_table(tmp_path / "bad.parquet", name)


@pytest.mark.parametrize("name,column", [("assertions", "score"), ("evidence", "n_total_for_source"), ("levels", "value")])
def test_wrongly_typed_column_fails(built, tmp_path, name, column):
    out, _, _ = built
    table = read_table(out / "tables" / f"{name}.parquet", name)
    i = table.schema.get_field_index(column)
    bad = table.set_column(i, column, table.column(column).cast(pa.string()))
    pq.write_table(bad, tmp_path / "bad.parquet")
    with pytest.raises(ValueError, match=f"column '{column}' has type string"):
        read_table(tmp_path / "bad.parquet", name)


def test_unknown_layer_and_null_required_value_fail(built):
    out, _, _ = built
    table = read_table(out / "tables" / "assertions.parquet", "assertions")
    i = table.schema.get_field_index("licence_layer")
    with pytest.raises(ValueError, match="unknown licence_layer"):
        validate_table(table.set_column(i, "licence_layer", pa.array(["open"] * table.num_rows)), "assertions")
    with pytest.raises(ValueError, match="'licence_layer' has"):
        validate_table(table.set_column(i, "licence_layer", pa.nulls(table.num_rows, pa.string())), "assertions")


def test_every_row_has_a_licence_layer(built):
    out, _, _ = built
    for name in ("assertions", "evidence", "levels"):
        col = read_table(out / "tables" / f"{name}.parquet", name).column("licence_layer")
        assert col.null_count == 0
        assert set(col.to_pylist()) <= set(LAYERS)


def test_licence_table_names_its_url_and_never_calls_an_unclear_source_open():
    table = load_licence_table()
    assert all(r["url"].startswith("https://") and r["read_on"] == "2026-12-01" for r in table.values())
    assert not [k for k, r in table.items()
                if r["licence_layer"] == "open_core" and r["licence_as_read"] == "not on the licence page"]
    assert table["chembl"]["licence_layer"] == "share_alike"
    for src in ("europepmc", "gene2phenotype", "ttd", "PRIDE", "clinical_precedence", "tabula_sapiens"):
        assert table[src]["licence_layer"] == "unreviewed"
    for src in ("genomics_england", "cancer_gene_census"):
        assert table[src]["licence_layer"] == "restricted"
    for src in ("impc", "DICE", "ema", "pmda", "eva", "eva_somatic", "aact"):
        assert table[src]["licence_layer"] == "open_core"
        assert not table[src]["url"].startswith("https://platform-docs.opentargets.org/")


def test_unclassified_source_is_unreviewed_counted_and_absent_from_open_core(tmp_path):
    def add_source(doc):
        row = next(r for r in doc["response"]["data"]["disease"]["associatedTargets"]["rows"] if r["target"]["id"] == TSC2)
        row["datasourceScores"].append({"id": "made_up_source", "score": 0.99})

    raw = _copy_fixture_with(tmp_path, add_source)
    summary = build_open_targets_tables(raw, tmp_path / "tables")
    assert summary["sources_not_in_licence_table"] == {"made_up_source": {"assertions": 1}}
    assert summary["unreviewed_sources"]["made_up_source"] == {"assertions": 1}
    rows = read_table(tmp_path / "tables" / "assertions.parquet", "assertions").to_pylist()
    made_up = [r for r in rows if r["original_source"] == "made_up_source"]
    assert [(r["licence_layer"], r["licence"]) for r in made_up] == [("unreviewed", "not in the licence table")]

    compile_edge_views(tmp_path / "tables", tmp_path / "views")
    assert not [r for r in _view_rows(tmp_path / "views", "open_core") if r["original_source"] == "made_up_source"]
    assert [r for r in _view_rows(tmp_path / "views", "unreviewed") if r["original_source"] == "made_up_source"]


def test_open_core_view_holds_no_row_from_another_layer(built):
    out, _, views = built
    for table in ("edges", "levels"):
        rows = _view_rows(out / "views", "open_core", table)
        assert rows and {r["licence_layer"] for r in rows} == {"open_core"}
        assert not [r for r in rows if "SA" in r["licence"] or r["original_source"] == "chembl"]
    sa = _view_rows(out / "views", "share_alike")
    assert sa and {r["licence_layer"] for r in sa} == {"share_alike"}
    assert not (out / "views" / "edges_combined.sqlite").exists()
    assert views["views"]["edges_share_alike.sqlite"]["licence_label"] == "share_alike: CC BY-SA 3.0"


def test_restricted_source_lands_in_the_restricted_view_only(built):
    out, _, views = built
    assert not [r for r in _view_rows(out / "views", "open_core") if r["original_source"] == "genomics_england"]
    restricted = _view_rows(out / "views", "restricted")
    panelapp = [r for r in restricted if r["original_source"] == "genomics_england"]
    assert {r["subject_id"] for r in panelapp} == {TSC2, TSC1}
    assert {r["licence_layer"] for r in restricted} == {"restricted"}
    assert views["views"]["edges_restricted.sqlite"]["licence_label"].startswith("restricted: ")


def test_overall_score_row_takes_its_strictest_input_layer(built):
    out, _, _ = built
    rows = read_table(out / "tables" / "assertions.parquet", "assertions").to_pylist()
    by_gene: dict[str, list[dict]] = {}
    for r in rows:
        if r["subject_type"] == "gene" and r["object_type"] == "disease":
            by_gene.setdefault(r["subject_id"], []).append(r)
    seen = set()
    for gene, rs in by_gene.items():
        overall = [r for r in rs if r["original_source"] == "open_targets"]
        inputs = [r["licence_layer"] for r in rs if r["original_source"] != "open_targets"]
        assert len(overall) == 1
        assert overall[0]["licence_layer"] == max(inputs, key=STRICTNESS.index)
        seen.add(overall[0]["licence_layer"])
    assert {"open_core", "unreviewed", "restricted"} <= seen


def test_a_restricted_input_makes_the_overall_row_restricted_even_with_unreviewed_inputs(built):
    out, _, _ = built
    rows = read_table(out / "tables" / "assertions.parquet", "assertions").to_pylist()
    for gene in (TSC2, TSC1):
        layers = {r["original_source"]: r["licence_layer"] for r in rows
                  if r["subject_id"] == gene and r["object_type"] == "disease"}
        assert layers["genomics_england"] == "restricted" and layers["europepmc"] == "unreviewed"
        assert layers["open_targets"] == "restricted"
    overall_in = lambda layer: {r["subject_id"] for r in _view_rows(out / "views", layer)
                                if r["original_source"] == "open_targets"}
    assert {TSC2, TSC1} <= overall_in("restricted")
    assert not {TSC2, TSC1} & overall_in("unreviewed")


def test_combined_view_of_all_layers_is_labelled_restricted(built, tmp_path):
    out, _, _ = built
    summary = compile_edge_views(out / "tables", tmp_path / "views", combine=list(LAYERS))
    assert summary["views"]["edges_combined.sqlite"]["licence_label"].startswith("restricted: ")
    assert disease_query(tmp_path / "views", DISEASE, layer="combined")["licence_label"].startswith("restricted: ")
    summary = compile_edge_views(out / "tables", tmp_path / "views2", combine=["open_core", "unreviewed"])
    assert summary["views"]["edges_combined.sqlite"]["licence_label"].startswith("unreviewed: ")


def test_combined_view_only_on_request_and_labelled_most_restrictive(built, tmp_path):
    out, _, _ = built
    summary = compile_edge_views(out / "tables", tmp_path / "views", combine=["open_core", "share_alike"])
    assert summary["views"]["edges_combined.sqlite"]["licence_label"] == "share_alike: CC BY-SA 3.0"
    result = disease_query(tmp_path / "views", "MONDO_9999001", layer="combined")
    assert result["licence_label"].startswith("share_alike")
    assert [g["symbol"] for g in result["genes"][:2]] == ["SYNTH_GENE_A", "SYNTH_GENE_B"]


def test_disease_query_returns_tsc2_and_tsc1_first_with_sources(built):
    out, _, _ = built
    result = disease_query(out / "views", "MONDO_9999001", layer="open_core")
    top = result["genes"][:2]
    assert [g["gene_id"] for g in top] == [TSC2, TSC1]
    for g in top:
        assert {e["source"] for e in g["edges"]} == {"uniprot_variants", "uniprot_literature", "orphanet", "eva",
                                                     "eva_somatic"}
        assert {e["release"] for e in g["edges"]} == {"26.09"}
        assert all(e["score"] is not None and e["licence_layer"] == "open_core" for e in g["edges"])
        assert g["rank_basis"] == "highest source score in this view"
    assert all(e["source"] != "open_targets" for g in top for e in g["edges"])


def test_combined_view_ranks_by_the_open_targets_overall_score(built, tmp_path):
    out, _, _ = built
    compile_edge_views(out / "tables", tmp_path / "views", combine=list(LAYERS))
    result = disease_query(tmp_path / "views", "MONDO:9999001", layer="combined")
    assert [g["gene_id"] for g in result["genes"][:3]] == [TSC2, TSC1, FKBP1A]
    assert result["genes"][0]["rank_basis"] == "open_targets overall score"
    assert result["genes"][0]["rank_score"] == pytest.approx(0.9000, abs=1e-4)


def test_drug_targets_are_absent_from_open_core_and_present_in_share_alike(built):
    out, _, _ = built
    oc = disease_query(out / "views", DISEASE, layer="open_core")["drugs"]
    assert oc and all(d["targets"] == [] for d in oc)
    assert {l["source"] for d in oc for l in d["disease_links"]} <= {"aact", "ema", "pmda"}
    sa = disease_query(out / "views", DISEASE, layer="share_alike")["drugs"]
    ever = next(d for d in sa if d["drug_id"] == EVEROLIMUS)
    assert [(t["symbol"], t["action"], t["source"]) for t in ever["targets"]] == [("SYNTH_GENE_C", "INHIBITOR", "chembl")]
    assert [l["source"] for l in ever["disease_links"]] == ["chembl"]
    assert all(t["licence_layer"] == "share_alike" for d in sa for t in d["targets"])


def test_expression_part_is_labelled_as_healthy_tissue_expression(built):
    out, _, _ = built
    result = disease_query(out / "views", DISEASE, layer="open_core")
    assert result["expression_label"] == EXPRESSION_LABEL
    assert "not a statement that the disease affects" in EXPRESSION_LABEL
    tsc2 = next(g for g in result["expression"] if g["gene_id"] == TSC2)
    assert [s["source"] for s in tsc2["by_source"]] == ["DICE", "gtex"]
    assert tsc2["by_source"][1]["top_tissues"][0]["tissue_id"].startswith("UBERON:")
    assert tsc2["by_source"][0]["top_cell_types"][0]["cell_type_id"].startswith("CL:")
    unrev = disease_query(out / "views", DISEASE, layer="unreviewed")
    tsc2_u = next(g for g in unrev["expression"] if g["gene_id"] == TSC2)
    ts = next(s for s in tsc2_u["by_source"] if s["source"] == "tabula_sapiens")
    assert ts["top_cell_types"] and ts["top_cell_types"][0]["cell_type_id"].startswith("CL:")


def test_contributed_row_contradicts_an_imported_edge_without_replacing_it(built, tmp_path):
    out, _, _ = built
    imported = [r for r in read_table(out / "tables" / "assertions.parquet", "assertions").to_pylist()
                if r["subject_id"] == TSC2 and r["original_source"] == "uniprot_variants"]
    assert len(imported) == 1
    contributed = {name: None for name in SCHEMAS["assertions"].names}
    contributed.update(
        assertion_id="a4b-test-0001", subject_id=TSC2, subject_type="gene", subject_name="TSC2",
        object_id=DISEASE, object_type="disease", object_name="tuberous sclerosis",
        relationship_type="not_associated_with", relationship_source="not_associated_with",
        original_source="a4b_contributor_test", release="a4b-test", publication_ids=[],
        source_tier="T1", licence="CC BY 4.0", licence_layer="open_core",
    )
    pq.write_table(pa.Table.from_pylist([contributed], schema=SCHEMAS["assertions"]), tmp_path / "contributed.parquet")
    compile_edge_views(out / "tables", tmp_path / "views", contributed=[tmp_path / "contributed.parquet"])

    rows = [r for r in _view_rows(tmp_path / "views", "open_core") if r["subject_id"] == TSC2]
    by_source = {r["original_source"]: r for r in rows}
    assert by_source["a4b_contributor_test"]["relationship_type"] == "not_associated_with"
    kept = by_source["uniprot_variants"]
    for key, value in imported[0].items():
        assert kept[key] == (";".join(value) if key == "publication_ids" else value), key

    gene = next(g for g in disease_query(tmp_path / "views", DISEASE)["genes"] if g["gene_id"] == TSC2)
    sources = {(e["source"], e["relationship_type"]) for e in gene["edges"]}
    assert ("uniprot_variants", None) in sources and ("a4b_contributor_test", "not_associated_with") in sources

    contributed["assertion_id"] = imported[0]["assertion_id"]
    pq.write_table(pa.Table.from_pylist([contributed], schema=SCHEMAS["assertions"]), tmp_path / "overwrite.parquet")
    with pytest.raises(ValueError, match="never overwritten"):
        compile_edge_views(out / "tables", tmp_path / "views2", contributed=[tmp_path / "overwrite.parquet"])


def test_symlinks_are_refused(built, tmp_path):
    out, _, _ = built
    raw = tmp_path / "raw"
    shutil.copytree(FIXTURE, raw)
    (raw / "manifest.json").unlink()
    (raw / "manifest.json").symlink_to(FIXTURE / "manifest.json")
    with pytest.raises(ValueError, match="symlink"):
        build_open_targets_tables(raw, tmp_path / "t1")
    (tmp_path / "linked_raw").symlink_to(FIXTURE)
    with pytest.raises(ValueError, match="symlink"):
        build_open_targets_tables(tmp_path / "linked_raw", tmp_path / "t2")
    tables = tmp_path / "tables"
    tables.mkdir()
    for name in ("assertions", "levels"):
        (tables / f"{name}.parquet").symlink_to(out / "tables" / f"{name}.parquet")
    with pytest.raises(ValueError, match="symlink"):
        compile_edge_views(tables, tmp_path / "views")
    (tmp_path / "contributed.parquet").symlink_to(out / "tables" / "assertions.parquet")
    with pytest.raises(ValueError, match="symlink"):
        compile_edge_views(out / "tables", tmp_path / "views2", contributed=[tmp_path / "contributed.parquet"])
    (tmp_path / "linked_views").symlink_to(out / "views")
    with pytest.raises(ValueError, match="symlink"):
        disease_query(tmp_path / "linked_views", DISEASE)
    views = tmp_path / "views3"
    views.mkdir()
    (views / "edges_open_core.sqlite").symlink_to(out / "views" / "edges_open_core.sqlite")
    with pytest.raises(ValueError, match="symlink"):
        disease_query(views, DISEASE)


def test_raw_file_changed_after_fetch_is_refused(tmp_path):
    raw = tmp_path / "raw"
    shutil.copytree(FIXTURE, raw)
    (raw / "drugs.json").write_text((raw / "drugs.json").read_text().replace("SYNTHDRUG GAMMA", "SYNTHDRUG GAMMAZ"))
    with pytest.raises(ValueError, match="sha256"):
        build_open_targets_tables(raw, tmp_path / "tables")


def test_existing_outputs_are_not_overwritten(built):
    out, _, _ = built
    with pytest.raises(FileExistsError):
        build_open_targets_tables(FIXTURE, out / "tables")
    with pytest.raises(FileExistsError):
        compile_edge_views(out / "tables", out / "views")


def test_cli_builds_compiles_and_queries(tmp_path, capsys):
    assert main(["ot-build-tables", str(FIXTURE), "--out-dir", str(tmp_path / "tables")]) == 0
    assert main(["compile-edges", "--tables-dir", str(tmp_path / "tables"), "--out-dir", str(tmp_path / "views")]) == 0
    capsys.readouterr()
    assert main(["disease-query", "MONDO_9999001", "--views-dir", str(tmp_path / "views"), "--layer", "open_core"]) == 0
    text = capsys.readouterr().out
    assert "SYNTH_GENE_A (ENSG99900000001)" in text and EXPRESSION_LABEL in text
    assert main(["disease-query", "MONDO_9999001", "--views-dir", str(tmp_path / "views"), "--layer", "share_alike",
                 "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["drugs"][0]["drug_id"] == EVEROLIMUS


def _fresh_python(code: str, pythonpath: Path, cwd: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = str(pythonpath)
    return subprocess.run([sys.executable, "-c", code], cwd=cwd, env=env, capture_output=True, text=True, timeout=300)


def test_importing_a4b_imports_first_leaves_sqlite3_and_the_compiler_usable(tmp_path):
    res = _fresh_python("import a4b.imports, sqlite3, a4b.compiler; sqlite3.connect(':memory:'); print('ok')",
                        REPO_ROOT / "src", tmp_path)
    assert res.returncode == 0 and res.stdout.strip() == "ok", res.stderr


def test_licence_table_ships_with_a_non_editable_install(tmp_path):
    src = tmp_path / "pkg"
    shutil.copytree(REPO_ROOT / "src" / "a4b", src / "src" / "a4b", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("pyproject.toml", "README.md"):
        shutil.copy(REPO_ROOT / name, src / name)
    site = tmp_path / "site"
    pip = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--no-deps", "--no-build-isolation", "--no-index", "--quiet",
         "--target", str(site), str(src)],
        capture_output=True, text=True, timeout=300,
    )
    assert pip.returncode == 0, pip.stderr
    res = _fresh_python(
        "import a4b.imports as m; print(m.LICENCE_TABLE); print(len(m.load_licence_table()))", site, tmp_path
    )
    assert res.returncode == 0, res.stderr
    path, n = res.stdout.split()
    assert Path(path) == site / "a4b" / "open_targets_sources.tsv"
    assert int(n) == len(load_licence_table())


def _contributed(tmp_path: Path, name: str, **fields) -> Path:
    row = {n: None for n in SCHEMAS["assertions"].names}
    row.update(subject_id="CHEMBL27", subject_type="drug", subject_name="PROPRANOLOL", object_id="ENSG00000043591",
               object_type="gene", object_name="ADRB1", relationship_source="ANTAGONIST", release="26.09",
               publication_ids=[], source_tier="T0", licence="CC BY 4.0", licence_layer="open_core")
    row.update(fields)
    path = tmp_path / f"{name}.parquet"
    pq.write_table(pa.Table.from_pylist([row], schema=SCHEMAS["assertions"]), path)
    return path


def test_contributed_copy_of_a_share_alike_row_cannot_enter_the_open_core(built, tmp_path):
    out, _, _ = built
    launder = _contributed(tmp_path, "launder", assertion_id="launder-1", original_source="chembl",
                           aggregator="open_targets")
    with pytest.raises(ValueError, match=r"launder-1 \(chembl: declares open_core, source is share_alike\)"):
        compile_edge_views(out / "tables", tmp_path / "views", contributed=[launder])
    assert not (tmp_path / "views" / "edges_open_core.sqlite").exists()
    unlisted = _contributed(tmp_path, "unlisted", assertion_id="launder-2", original_source="some_new_ot_source",
                            aggregator="open_targets")
    with pytest.raises(ValueError, match="launder-2 .*source is unreviewed"):
        compile_edge_views(out / "tables", tmp_path / "views", contributed=[unlisted])


def test_contributed_row_from_a_source_outside_the_table_goes_through(built, tmp_path):
    out, _, _ = built
    ok = _contributed(tmp_path, "ok", assertion_id="a4b-test-0002", original_source="a4b_contributor_test",
                      source_tier="T1")
    compile_edge_views(out / "tables", tmp_path / "views", contributed=[ok])
    rows = [r for r in _view_rows(tmp_path / "views", "open_core") if r["assertion_id"] == "a4b-test-0002"]
    assert [(r["original_source"], r["licence_layer"]) for r in rows] == [("a4b_contributor_test", "open_core")]


@pytest.mark.parametrize("module", ["a4b.imports", "a4b.compiler", "a4b.registry"])
def test_pyarrow_before_compiler_or_imports_gives_the_clear_message(tmp_path, module):
    res = _fresh_python(f"import pyarrow, {module}, sqlite3; print('ok')", REPO_ROOT / "src", tmp_path)
    if res.returncode:
        assert "Import a4b (or sqlite3) before pyarrow" in res.stderr, res.stderr
    else:
        assert res.stdout.strip() == "ok"


def test_contributed_restricted_source_cannot_be_relabelled_unreviewed(built, tmp_path):
    out, _, _ = built
    cgc = _contributed(tmp_path, "cgc", assertion_id="cgc-1", original_source="cancer_gene_census",
                       licence_layer="unreviewed")
    with pytest.raises(ValueError, match=r"cgc-1 \(cancer_gene_census: declares unreviewed, source is restricted\)"):
        compile_edge_views(out / "tables", tmp_path / "views", contributed=[cgc])
    epmc = _contributed(tmp_path, "epmc", assertion_id="epmc-1", original_source="europepmc", licence_layer="restricted")
    compile_edge_views(out / "tables", tmp_path / "views2", contributed=[epmc])
    assert [r["assertion_id"] for r in _view_rows(tmp_path / "views2", "restricted") if r["assertion_id"] == "epmc-1"]


def test_drug_link_without_detail_or_without_stages_is_shown_as_given(built, tmp_path):
    out, _, _ = built
    common = dict(object_id=DISEASE, object_type="disease", object_name="tuberous sclerosis",
                  relationship_source="treats", original_source="a4b_contributor_test", source_tier="T1")
    none = _contributed(tmp_path, "nodetail", assertion_id="d-1", subject_id="CHEMBL_TEST1", subject_name="DRUG ONE",
                        **common)
    other = _contributed(tmp_path, "otherdetail", assertion_id="d-2", subject_id="CHEMBL_TEST2", subject_name="DRUG TWO",
                         source_detail=json.dumps({"trial": "NCT0"}), **common)
    compile_edge_views(out / "tables", tmp_path / "views", contributed=[none, other])
    result = disease_query(tmp_path / "views", DISEASE, layer="open_core")
    drugs = {d["drug_id"]: d for d in result["drugs"]}
    assert drugs["CHEMBL_TEST1"]["disease_links"][0]["detail"] is None
    assert drugs["CHEMBL_TEST2"]["disease_links"][0]["detail"] == {"trial": "NCT0"}
    text = render_disease_query(result)
    assert "DRUG ONE (CHEMBL_TEST1): disease links [a4b_contributor_test (no detail given)]" in text
    assert 'a4b_contributor_test (no clinical stage given; detail: {"trial": "NCT0"})' in text


def test_fetch_script_requires_an_output_folder():
    res = subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "fetch_open_targets_slice.py"), "MONDO_0001734"],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 2 and "--out-root" in res.stderr


def test_fetch_partitions_associations_by_bfilter_when_count_exceeds_max_rows(tmp_path, monkeypatch):
    """When associatedTargets.count > max_rows, fetch partitions by Ensembl ID prefix without overlap or loss."""
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import fetch_open_targets_slice as fots
    import verify_ot_slice as vos

    all_targets = [
        {"target": {"id": "ENSG00000000001", "approvedSymbol": "G1"}, "score": 0.9,
         "datatypeScores": [{"id": "genetic_association", "score": 0.9}],
         "datasourceScores": [{"id": "eva", "score": 0.9}]},
        {"target": {"id": "ENSG00000100001", "approvedSymbol": "G2"}, "score": 0.8,
         "datatypeScores": [{"id": "genetic_association", "score": 0.8}],
         "datasourceScores": [{"id": "eva", "score": 0.8}]},
        {"target": {"id": "ENSG00000100002", "approvedSymbol": "G3"}, "score": 0.7,
         "datatypeScores": [{"id": "genetic_association", "score": 0.7}],
         "datasourceScores": [{"id": "eva", "score": 0.7}]},
        {"target": {"id": "ENSG00000110001", "approvedSymbol": "G4"}, "score": 0.6,
         "datatypeScores": [{"id": "genetic_association", "score": 0.6}],
         "datasourceScores": [{"id": "eva", "score": 0.6}]},
        {"target": {"id": "ENSG00000200001", "approvedSymbol": "G5"}, "score": 0.5,
         "datatypeScores": [{"id": "genetic_association", "score": 0.5}],
         "datasourceScores": [{"id": "eva", "score": 0.5}]},
    ]

    def fake_post(self, query, variables):
        if "meta {" in query:
            return {"data": {"meta": {"apiVersion": {"x": 26, "y": 9, "z": 0},
                                      "dataVersion": {"year": 26, "month": 9, "iteration": None}}}}
        if "associatedTargets(" in query:
            bf = variables.get("BFilter") or variables.get("bf")
            pool = [r for r in all_targets if r["target"]["id"].startswith(bf)] if bf else all_targets
            size = variables["size"]
            return {"data": {"disease": {"id": "MONDO_9999002", "name": "synthetic partitioned disease",
                                         "associatedTargets": {"count": len(pool), "rows": pool[:size]}}}}
        if "drugAndClinicalCandidates" in query:
            return {"data": {"disease": {"id": "MONDO_9999002",
                                         "drugAndClinicalCandidates": {"count": 0, "rows": []}}}}
        if "evidences(" in query:
            return {"data": {"disease": {"evidences": {"count": 0, "rows": []}}}}
        if "baselineExpression(" in query:
            gene = variables["gene"]
            return {"data": {"target": {"id": gene, "approvedSymbol": "G1",
                                        "baselineExpression": {"count": 0, "rows": []}}}}
        raise AssertionError(f"unexpected query: {query}")

    monkeypatch.setattr(fots.Client, "post", fake_post)
    raw_dir = fots.fetch("MONDO_9999002", tmp_path / "out", top_n=1, evidence_per_source=5, max_rows=2, pause_s=0.0)
    manifest = json.loads((raw_dir / "manifest.json").read_text(encoding="utf-8"))
    assoc_files = [r["file"] for r in manifest["requests"] if r["kind"] == "associations"]
    assert assoc_files[0] == "associations_total.json"
    assert "associations_ENSG0000010.json" in assoc_files
    assert "associations_ENSG0000011.json" in assoc_files
    assert vos.verify_ot_slice(raw_dir, disease_id="MONDO_9999002", mode="raw")["disease_id"] == "MONDO_9999002"
    summary = build_open_targets_tables(raw_dir, tmp_path / "tables")
    assert summary["open_targets_overall_rows_by_layer"] == {"open_core": 5}


@pytest.mark.parametrize("detail,expected", [
    ('{"clinicalStages": null}', 'no clinical stage given; detail: {"clinicalStages": null}'),
    ('{"clinicalStages": ["PHASE_2", null]}', 'no clinical stage given; detail: {"clinicalStages": ["PHASE_2", null]}'),
    ('{"clinicalStages": "PHASE_2"}', 'no clinical stage given; detail: {"clinicalStages": "PHASE_2"}'),
    ('{"clinicalStages": ["PHASE_2", "PHASE_3"]}', "PHASE_2/PHASE_3"),
])
def test_clinical_stages_are_used_only_when_they_are_a_list_of_strings(built, tmp_path, detail, expected):
    out, _, _ = built
    row = _contributed(tmp_path, "d", assertion_id="d-1", subject_id="CHEMBL_T", subject_name=None, object_id=DISEASE,
                       object_type="disease", relationship_source="treats", original_source="a4b_contributor_test",
                       source_tier="T1", source_detail=detail)
    compile_edge_views(out / "tables", tmp_path / "views", contributed=[row])
    result = disease_query(tmp_path / "views", DISEASE)
    link = next(d for d in result["drugs"] if d["drug_id"] == "CHEMBL_T")["disease_links"][0]
    assert link["detail"] == json.loads(detail)
    assert f"no name given (CHEMBL_T): disease links [a4b_contributor_test ({expected})]" in render_disease_query(result)


@pytest.mark.parametrize("detail", ["not json", "[]", "123", '"a string"'])
def test_source_detail_that_is_not_a_json_object_is_refused_with_the_row_named(built, tmp_path, detail):
    out, _, _ = built
    row = _contributed(tmp_path, "bad", assertion_id="bad-detail-1", original_source="a4b_contributor_test",
                       source_detail=detail)
    with pytest.raises(ValueError, match=r"source_detail must be absent or a JSON object; rows \['bad-detail-1'\]"):
        compile_edge_views(out / "tables", tmp_path / "views", contributed=[row])


def test_imported_table_with_a_malformed_detail_is_refused(built, tmp_path):
    out, _, _ = built
    table = read_table(out / "tables" / "assertions.parquet", "assertions")
    details = table.column("source_detail").to_pylist()
    i = next(k for k, d in enumerate(details) if d is not None and "clinicalStages" in d)
    details[i] = details[i][:-1]
    bad = table.set_column(table.schema.get_field_index("source_detail"), "source_detail",
                           pa.array(details, pa.string()))
    pq.write_table(bad, tmp_path / "assertions.parquet")
    victim = table.column("assertion_id")[i].as_py()
    with pytest.raises(ValueError, match=f"source_detail must be absent or a JSON object; rows \\['{victim}'\\]"):
        read_table(tmp_path / "assertions.parquet", "assertions")
    imported = [d for d in table.column("source_detail").to_pylist() if d is not None]
    assert imported and all(isinstance(json.loads(d), dict) for d in imported)


def test_publication_ids_with_a_null_item_are_refused(built, tmp_path):
    out, _, _ = built
    row = _contributed(tmp_path, "nullpub", assertion_id="nullpub-1", original_source="a4b_contributor_test",
                       publication_ids=["123", None])
    with pytest.raises(ValueError, match=r"publication_ids holds a null item in rows \['nullpub-1'\]"):
        compile_edge_views(out / "tables", tmp_path / "views", contributed=[row])
