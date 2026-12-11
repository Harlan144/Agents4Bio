"""Tests for `a4b lookup --batch --compact`: batching, kind:term prefixes, compact formatting, and legacy compatibility."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
from pathlib import Path
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import cli
from a4b.registry import Registry

FAKE_TAXON = "NCBITaxon:9606"
BIG_SYNONYMS = [f"very_long_synonym_entry_{i:02d}_padding_for_size_check" for i in range(30)]

V1_TERMS = [
    {"id": "ENSG00000165699", "type": "gene", "taxon": FAKE_TAXON, "name": "TSC1", "synonyms": ["LAM", *BIG_SYNONYMS]},
    {"id": "ENSG00000103197", "type": "gene", "taxon": FAKE_TAXON, "name": "TSC2", "synonyms": ["TSC4"]},
    {"id": "MONDO:0001734", "type": "disease", "name": "tuberous sclerosis", "synonyms": ["TSC", *BIG_SYNONYMS]},
    {"id": "GO:0008150", "type": "phenotype", "name": "biological_process_stub", "synonyms": []},
    {"id": "CHEBI:167574", "type": "chemical", "name": "sirolimus", "synonyms": ["rapamycin", "sirolimus", *BIG_SYNONYMS]},
    {"id": "OBI:0000070", "type": "assay", "name": "genotyping assay", "synonyms": ["genotyping"]},
    # Terms for headroom & limit tests (exact/short invalid phenotypes rank ahead of longer valid MP terms)
    *({"id": f"HP:999000{i}", "type": "phenotype", "name": "FAKE_headroom", "synonyms": []} for i in range(6)),
    *({"id": f"MP:999000{i}", "type": "phenotype", "name": f"FAKE_headroom valid {i}", "synonyms": []} for i in range(4)),
    {"id": "HP:9999999", "type": "phenotype", "name": "FAKE_invalid_only", "synonyms": []},
    *({"id": f"FAKEGENE{i}", "type": "gene", "taxon": FAKE_TAXON, "name": f"FAKE_multi_{i}", "synonyms": []} for i in range(6)),
]

SEED = {
    "registry_version": "FAKE_registry",
    "terms": [
        {"id": FAKE_TAXON, "type": "taxon", "name": "Homo sapiens", "synonyms": ["human"]},
    ],
}


@pytest.fixture(scope="module")
def reg(tmp_path_factory: pytest.TempPathFactory) -> Registry:
    data = tmp_path_factory.mktemp("lookup_batch") / "registry"
    data.mkdir()
    (data / "seed_terms.yaml").write_text(yaml.safe_dump(SEED), encoding="utf-8")
    taxon = {"id": FAKE_TAXON, "type": "taxon", "name": "Homo sapiens", "rank": "species", "synonyms": ["human"]}
    header = "\t".join([
        "mouse_gene", "human_gene", "relation_type", "ensembl_homology_type", "member_type",
        "is_high_confidence", "goc_score", "wga_coverage",
    ])
    texts = {
        "terms.jsonl.gz": "".join(json.dumps(t) + "\n" for t in V1_TERMS),
        "taxa.jsonl.gz": json.dumps(taxon) + "\n",
        "orthologs.tsv.gz": header + "\n",
        "parents.tsv.gz": "child_id\tparent_id\trelation\n",
    }
    block = {}
    for name, text in texts.items():
        with gzip.open(data / name, "wt", encoding="utf-8") as f:
            f.write(text)
        block[name] = {"file": name, "sha256": hashlib.sha256((data / name).read_bytes()).hexdigest()}
    manifest = {
        "snapshot": block["terms.jsonl.gz"],
        "species_taxa": block["taxa.jsonl.gz"],
        "parents": {**block["parents.tsv.gz"], "relations": 0},
        "orthologs": {
            **block["orthologs.tsv.gz"],
            "taxon": FAKE_TAXON,
            "source": "FAKE_source",
            "release": "FAKE_release",
            "relations": 0,
        },
    }
    (data / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    return Registry.load(data.parent)


@pytest.fixture
def run_cli(reg: Registry, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    load_calls = 0

    def fake_load(cls, **kwargs):
        nonlocal load_calls
        load_calls += 1
        return reg

    monkeypatch.setattr(cli.Registry, "load", classmethod(fake_load))

    def _run(*argv: str, stdin_text: str | None = None) -> tuple[int, str, str, int]:
        nonlocal load_calls
        before = load_calls
        if stdin_text is not None:
            monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text))
        rc = cli.main(["lookup", *argv])
        captured = capsys.readouterr()
        return rc, captured.out, captured.err, load_calls - before

    return _run


def test_legacy_single_query_exact_json_output(run_cli, reg: Registry) -> None:
    rc, out, _, loads = run_cli("TSC1")
    assert rc == 0
    assert loads == 1
    expected = list(reg.lookup("TSC1", limit=10))
    assert out == json.dumps(expected, indent=2) + "\n"

    rc_lim, out_lim, _, _ = run_cli("FAKE_multi", "--limit", "2")
    assert rc_lim == 0
    assert len(json.loads(out_lim)) == 2

    # Non-batch mode must not interpret kind: prefix
    rc_colon, out_colon, _, _ = run_cli("gene:TSC1")
    assert rc_colon == 0
    assert json.loads(out_colon) == []


def test_batch_opens_registry_exactly_once(run_cli) -> None:
    rc, out, _, loads = run_cli("--batch", "gene:TSC1", "disease:tuberous sclerosis", "chemical:rapamycin")
    assert rc == 0
    assert loads == 1
    rows = json.loads(out)
    assert [r["query"] for r in rows] == ["gene:TSC1", "disease:tuberous sclerosis", "chemical:rapamycin"]
    assert [r["kind"] for r in rows] == ["gene", "disease", "chemical"]
    assert [r["hits"][0]["id"] for r in rows] == ["ENSG00000165699", "MONDO:0001734", "CHEBI:167574"]

    rc_c, out_c, _, loads_c = run_cli("--batch", "--compact", "gene:TSC1", "MONDO:0001734")
    assert rc_c == 0
    assert loads_c == 1
    assert "# gene:TSC1" in out_c and "# MONDO:0001734" in out_c


def test_batch_kind_prefixes_vs_curies_and_default_kind(run_cli) -> None:
    rc, out, _, _ = run_cli(
        "--batch",
        "gene:TSC1",
        "MONDO:0001734",
        "GO:0008150",
        "CHEBI:167574",
        "NCBITaxon:9606",
        "unknownprefix:TSC1",
    )
    assert rc == 0
    rows = {r["query"]: r for r in json.loads(out)}
    assert rows["gene:TSC1"]["kind"] == "gene"
    assert rows["gene:TSC1"]["hits"][0]["id"] == "ENSG00000165699"

    assert rows["MONDO:0001734"]["kind"] is None
    assert rows["MONDO:0001734"]["hits"][0]["id"] == "MONDO:0001734"

    assert rows["GO:0008150"]["kind"] is None
    assert rows["GO:0008150"]["hits"][0]["id"] == "GO:0008150"
    assert cli.NOT_A_0_2_PHENOTYPE_ID in rows["GO:0008150"]["hits"][0]

    assert rows["CHEBI:167574"]["kind"] is None
    assert rows["CHEBI:167574"]["hits"][0]["id"] == "CHEBI:167574"

    assert rows["NCBITaxon:9606"]["kind"] is None
    assert rows["unknownprefix:TSC1"]["kind"] is None

    # --kind applies only to unprefixed queries; kind: prefix overrides for that item
    rc_k, out_k, _, _ = run_cli("--batch", "--kind", "chemical", "rapamycin", "gene:TSC1", "MONDO:0001734")
    assert rc_k == 0
    rows_k = {r["query"]: r for r in json.loads(out_k)}
    assert rows_k["rapamycin"]["kind"] == "chemical"
    assert rows_k["rapamycin"]["hits"][0]["id"] == "CHEBI:167574"
    assert rows_k["gene:TSC1"]["kind"] == "gene"
    assert rows_k["gene:TSC1"]["hits"][0]["id"] == "ENSG00000165699"
    assert rows_k["MONDO:0001734"]["kind"] == "chemical"
    assert rows_k["MONDO:0001734"]["hits"] == []


def test_compact_default_limit_explicit_limit_and_matched_synonym(run_cli, reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    # Default limit in --compact is 3
    rc, out, _, _ = run_cli("FAKE_multi", "--compact")
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 3
    assert all(not line.startswith("#") for line in lines)
    assert lines[0] == "FAKEGENE0 | gene | FAKE_multi_0"

    # Explicit --limit overrides compact default 3
    rc_5, out_5, _, _ = run_cli("FAKE_multi", "--compact", "--limit", "5")
    assert rc_5 == 0
    assert len(out_5.strip().splitlines()) == 5

    # Synonym match appends ` | matched: <syn>` only when different from <name>
    rc_syn, out_syn, _, _ = run_cli("rapamycin", "--compact")
    assert rc_syn == 0
    assert out_syn.strip() == "CHEBI:167574 | chemical | sirolimus | matched: rapamycin"

    rc_name, out_name, _, _ = run_cli("sirolimus", "--compact")
    assert rc_name == 0
    assert out_name.strip() == "CHEBI:167574 | chemical | sirolimus"

    # Unmatched query in --compact prints (no matches)
    rc_none, out_none, _, _ = run_cli("qqzx_nonexistent", "--compact")
    assert rc_none == 0
    assert out_none.strip() == "(no matches)"

    # Explicit matched_synonym key on hit dict is honored and omitted if equal to name
    def fake_lookup(query, **kwargs):
        return [
            {"id": "X:1", "type": "gene", "name": "Alpha", "synonyms": [], "matched_synonym": "AliasA"},
            {"id": "X:2", "type": "gene", "name": "Beta", "synonyms": [], "matched_synonym": "Beta"},
        ]

    monkeypatch.setattr(reg, "lookup", fake_lookup)
    rc_m, out_m, _, _ = run_cli("Alpha", "--compact")
    assert rc_m == 0
    assert out_m.strip().splitlines() == [
        "X:1 | gene | Alpha | matched: AliasA",
        "X:2 | gene | Beta",
    ]


def test_compact_hides_non_02_phenotypes_with_headroom(run_cli) -> None:
    # Legacy JSON at limit=3 is crowded out by the 3 top-ranking HP:999000x terms
    rc_json, out_json, _, _ = run_cli("FAKE_headroom", "--kind", "phenotype", "--limit", "3")
    assert rc_json == 0
    json_hits = json.loads(out_json)
    assert len(json_hits) == 3
    assert all(h["id"].startswith("HP:") and cli.NOT_A_0_2_PHENOTYPE_ID in h for h in json_hits)

    # --compact fetches extra headroom, filters out NOT_A_0_2_PHENOTYPE_ID, and surfaces 3 valid MP hits
    rc_cmp, out_cmp, _, _ = run_cli("FAKE_headroom", "--kind", "phenotype", "--compact")
    assert rc_cmp == 0
    cmp_lines = out_cmp.strip().splitlines()
    assert len(cmp_lines) == 3
    assert all(line.startswith("MP:999000") for line in cmp_lines)
    assert "HP:" not in out_cmp

    # Unfiltered --compact also hides invalid phenotypes and surfaces valid ones up to limit
    rc_mix, out_mix, _, _ = run_cli("FAKE_headroom", "--compact", "--limit", "4")
    assert rc_mix == 0
    mix_lines = out_mix.strip().splitlines()
    assert len(mix_lines) == 4
    assert all(line.startswith("MP:999000") for line in mix_lines)

    # When only invalid phenotypes match, --compact reports (no matches)
    rc_only_inv, out_only_inv, _, _ = run_cli("FAKE_invalid_only", "--compact")
    assert rc_only_inv == 0
    assert out_only_inv.strip() == "(no matches)"


def test_batch_compact_headers_and_size_reduction(run_cli) -> None:
    queries = ["gene:TSC1", "MONDO:0001734", "chemical:rapamycin", "qqzx_missing"]
    rc_c, out_c, _, _ = run_cli("--batch", "--compact", *queries)
    rc_j, out_j, _, _ = run_cli("--batch", *queries)
    assert rc_c == 0 and rc_j == 0

    lines = out_c.strip().splitlines()
    assert lines == [
        "# gene:TSC1",
        "ENSG00000165699 | gene | TSC1",
        "# MONDO:0001734",
        "MONDO:0001734 | disease | tuberous sclerosis",
        "# chemical:rapamycin",
        "CHEBI:167574 | chemical | sirolimus | matched: rapamycin",
        "# qqzx_missing",
        "(no matches)",
    ]
    assert "very_long_synonym_entry" not in out_c
    assert "very_long_synonym_entry" in out_j
    assert len(out_c) < len(out_j) / 5


def test_batch_stdin_and_error_exit_codes(run_cli) -> None:
    stdin_payload = "\n  gene:TSC1  \n\n   \nMONDO:0001734\n  chemical:rapamycin\n"
    rc, out, _, loads = run_cli("--batch", "--compact", stdin_text=stdin_payload)
    assert rc == 0
    assert loads == 1
    assert out.strip().splitlines() == [
        "# gene:TSC1",
        "ENSG00000165699 | gene | TSC1",
        "# MONDO:0001734",
        "MONDO:0001734 | disease | tuberous sclerosis",
        "# chemical:rapamycin",
        "CHEBI:167574 | chemical | sirolimus | matched: rapamycin",
    ]

    # Explicit '-' reads stdin too
    rc_dash, out_dash, _, loads_dash = run_cli("--batch", "-", stdin_text="gene:TSC1\n")
    assert rc_dash == 0 and loads_dash == 1
    assert json.loads(out_dash)[0]["hits"][0]["id"] == "ENSG00000165699"

    # Empty stdin in --batch exits 2 without loading registry
    rc_empty, _, err_empty, loads_empty = run_cli("--batch", stdin_text="\n   \n")
    assert rc_empty == 2 and loads_empty == 0 and "at least one" in err_empty

    # Zero or multiple positional args without --batch exit 2 without loading registry
    rc_zero, _, err_zero, loads_zero = run_cli()
    assert rc_zero == 2 and loads_zero == 0 and "--batch" in err_zero

    rc_multi, _, err_multi, loads_multi = run_cli("TSC1", "TSC2")
    assert rc_multi == 2 and loads_multi == 0 and "--batch" in err_multi

    # Invalid --limit exits 2 without loading registry
    for bad_lim in ("0", "-2"):
        rc_lim, _, err_lim, loads_lim = run_cli("TSC1", "--limit", bad_lim)
        assert rc_lim == 2 and loads_lim == 0 and "--limit" in err_lim

    # Invalid --kind and --taxon exit 2 in both single and batch modes
    rc_kind, _, err_kind, _ = run_cli("--batch", "gene:TSC1", "--kind", "FAKE_kind")
    assert rc_kind == 2 and "FAKE_kind" in err_kind

    rc_taxon_kind, _, err_tk, _ = run_cli("--batch", "TSC1", "--kind", "taxon")
    assert rc_taxon_kind == 2 and "lookup-taxon" in err_tk

    rc_bad_taxon, _, err_bt, _ = run_cli("--batch", "TSC1", "--taxon", "9606")
    assert rc_bad_taxon == 2 and "NCBITaxon:" in err_bt
