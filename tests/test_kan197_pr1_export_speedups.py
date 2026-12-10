"""KAN-197 PR 1: algorithmic export speedups (CSafeLoader, single-pass paper.yaml, O(N*L) dataset_ids_seen,
bounded Registry memoisation with copy isolation, claims_map short-circuiting, and cached schema defs)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b._sqlite import sqlite3  # noqa: E402
from a4b.compiler import dataset_ids_seen  # noqa: E402
from a4b import normaliser, paper_check_v02, schema_v02, site  # noqa: E402
from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.registry import Registry, find_repo_root  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, SYNTH_GENE_A, with_synth_ot_registry  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def views(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("kan197_pr1_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views")
    return out / "views"


def _write_v02_entry(papers_root: Path, paper_id: str, contributor: str = "fake_alice") -> Path:
    dest = papers_root / paper_id[:7] / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.2", "paper_id": paper_id}
    paper_doc = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmcid": paper_id,
        "doi": None,
        "title": f"FAKE study for {paper_id}",
        "year": 2026,
        "journal": "FAKE Journal",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {"contributor": contributor, "agent": "fake-agent", "model": "fake-model"},
    }
    contexts = [
        {
            "context_id": "ctx1",
            "taxon": HUMAN,
            "anatomy": [{"kind": "anatomy", "label": "FAKE_TISSUE"}],
            "cell_type": [],
            "model_system": "human_in_vivo",
            "sex": "not_reported",
            "age_or_stage": "not_reported",
            "disease_state": {"kind": "disease", "id": DISEASE, "label": "tuberous sclerosis"},
        }
    ]
    experiments = [
        {
            "experiment_id": "exp1",
            "locator": "Figure 1",
            "assay": "UNRESOLVED:FAKE_ASSAY",
            "design": "cross_sectional",
            "context_id": "ctx1",
            "reported_n": "not_reported",
            "reported_unit": "not_reported",
            "data_availability": {"kind": "not_deposited", "accession_or_file": None},
        }
    ]
    claims = [
        {
            "claim_id": "c01",
            "subject": {"kind": "rna", "label": "FAKE_GENE_1"},
            "predicate": "differs_between",
            "object": {"kind": "disease", "id": DISEASE, "label": "tuberous sclerosis"},
            "direction": "increase",
            "comparison": {"type": "two_group", "comparator": {"label": "FAKE_CONTROL"}},
            "context_id": "ctx1",
            "significance": "not_reported",
            "claim_type": "qualitative_result",
            "asserted_strength": "associational",
            "author_certainty": "demonstrated",
            "backed_by": ["exp1"],
            "rests_on": "text",
            "locator": {"section": "Results"},
        }
    ]
    (dest / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (dest / "experiments.yaml").write_text(
        yaml.safe_dump({**head, "models": [], "contexts": contexts, "experiments": experiments}, sort_keys=False),
        encoding="utf-8",
    )
    (dest / "claims.yaml").write_text(
        yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False),
        encoding="utf-8",
    )
    return dest


def test_csafeloader_identical_on_stored_papers_examples_and_hostile_yaml(tmp_path: Path) -> None:
    assert hasattr(yaml, "CSafeLoader")
    assert schema_v02._YAML_LOADER is yaml.CSafeLoader

    yaml_files = sorted(
        list((REPO_ROOT / "papers").rglob("*.yaml")) + list((REPO_ROOT / "examples").rglob("*.yaml"))
    )
    assert len(yaml_files) >= 50
    for path in yaml_files:
        text = path.read_text(encoding="utf-8")
        assert schema_v02.safe_yaml_load(text) == yaml.safe_load(text), f"parse mismatch in {path}"

    for sample in ("", "# comment only\n", "a: 1\nb: [true, false, null, 1.5e-3]\n", "date: 2026-12-05\n"):
        assert schema_v02.safe_yaml_load(sample) == yaml.safe_load(sample)

    with pytest.raises(yaml.YAMLError):
        schema_v02.safe_yaml_load("key: [unclosed\n")

    # Tab after colon parity with yaml.SafeLoader (unquoted raises YAMLError; quoted still parses).
    for bad_tab in ("a:\t1\n", 'title:\t"x"\n', "a: \t1\n"):
        with pytest.raises(yaml.YAMLError):
            schema_v02.safe_yaml_load(bad_tab)
    assert schema_v02.safe_yaml_load('key: "a:\tb"\n') == {"key": "a:\tb"}
    assert schema_v02.safe_yaml_load("key: 'a:\tb'\n") == {"key": "a:\tb"}

    # Deep flow/block nesting and quote-bypass payloads raise RecursionError instead of segfaulting libyaml.
    hostile_payloads = (
        "[" * 100000 + "]" * 100000,
        "{" * 100000 + "}" * 100000,
        '["]]]",' * 100000 + "1" + "]" * 100000,
        '[-"x, ' + "[" * 100000 + "]" * 100000 + ', y"]',
        "[-'x, " + "[" * 100000 + "]" * 100000 + ", y']",
        '{a:"x, ' + "[" * 100000 + "]" * 100000 + ', y"}',
        "- " * 1000 + "1",
    )
    for payload in hostile_payloads:
        nest_res = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from a4b.schema_v02 import safe_yaml_load; safe_yaml_load(sys.stdin.read())",
            ],
            input=payload,
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")},
            capture_output=True,
            text=True,
            check=False,
        )
        assert nest_res.returncode > 0, f"expected Python exception, got rc={nest_res.returncode}"
        assert "RecursionError" in nest_res.stderr

    # Boundary tests: depth 200, 300, and _YAML_SAFELOADER_FLOW_DEPTH (400) parse cleanly; >400 raises RecursionError.
    for depth in (200, 300, schema_v02._YAML_SAFELOADER_FLOW_DEPTH):
        flow_sample = "[" * depth + "]" * depth
        assert schema_v02.safe_yaml_load(flow_sample) == yaml.safe_load(flow_sample)
    block_sample = "- " * schema_v02._YAML_SAFELOADER_FLOW_DEPTH + "1"
    assert schema_v02.safe_yaml_load(block_sample) == yaml.safe_load(block_sample)
    quoted_sample = 'a: "' + "[" * 500 + "]" * 500 + '"'
    assert schema_v02.safe_yaml_load(quoted_sample) == {"a": "[" * 500 + "]" * 500}
    over_limit = "[" * (schema_v02._YAML_SAFELOADER_FLOW_DEPTH + 1) + "]" * (schema_v02._YAML_SAFELOADER_FLOW_DEPTH + 1)
    with pytest.raises(RecursionError):
        schema_v02.safe_yaml_load(over_limit)

    # Untrusted-entry _NoAliasLoader remains untouched and still refuses aliases/alias bombs.
    bomb_lines = ['a0: &a0 ["x","x","x","x","x","x","x","x","x","x"]']
    bomb_lines += [f"a{i}: &a{i} [" + ",".join([f"*a{i - 1}"] * 10) + "]" for i in range(1, 12)]
    with pytest.raises(paper_check_v02._AliasUsed):
        yaml.load("\n".join(bomb_lines), Loader=paper_check_v02._NoAliasLoader)
    bomb_path = tmp_path / "bomb.yaml"
    bomb_path.write_text("\n".join(bomb_lines), encoding="utf-8")
    _, bomb_err = paper_check_v02._read_entry_file("claims", bomb_path)
    assert bomb_err is not None and "aliases" in bomb_err

    # Missing CSafeLoader warns loudly rather than falling back silently.
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    res = subprocess.run(
        [
            sys.executable,
            "-W",
            "error::RuntimeWarning",
            "-c",
            "import yaml; delattr(yaml, 'CSafeLoader'); import a4b.schema_v02",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert "CSafeLoader" in res.stderr


def test_single_pass_paper_yaml_in_export_site_data(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    pids = ["PMC0000901", "PMC0000902", "PMC0000903"]
    for pid in pids:
        _write_v02_entry(papers_root, pid)

    paper_reads: dict[Path, int] = {}
    orig_read_text = Path.read_text

    def counted_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == "paper.yaml" and self.resolve().is_relative_to(papers_root.resolve()):
            resolved = self.resolve()
            paper_reads[resolved] = paper_reads.get(resolved, 0) + 1
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted_read_text)
    out_dir = tmp_path / "export"
    summary = site.export_site_data([DISEASE], papers_root, views, out_dir, reg=reg)
    assert summary["counts"]["excluded_entries"] == 0
    assert len(paper_reads) == len(pids)
    assert all(count == 1 for count in paper_reads.values()), paper_reads


def _legacy_dataset_ids_seen(entries: list[dict[str, Any]]) -> dict[str, list[str]]:
    named = {
        d["dataset_id"]
        for e in entries
        for x in e["experiments"]
        for d in x.get("datasets") or []
        if d.get("dataset_id")
    }
    seen = {}
    for e in entries:
        text = json.dumps(
            [e["models"], e["contexts"], e["experiments"], [c["stored"] for c in e["claims"]]],
            ensure_ascii=False,
        )
        seen[e["paper_id"]] = sorted(
            d
            for d in named
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(d)}(?![A-Za-z0-9_])", text, flags=re.IGNORECASE)
        )
    return seen


def _make_entry_for_seen(
    paper_id: str,
    datasets: list[str],
    *,
    claim_text: str = "",
    context_note: str = "",
    model_note: str = "",
) -> dict[str, Any]:
    return {
        "paper_id": paper_id,
        "models": {"m1": {"note": model_note}} if model_note else {},
        "contexts": {"c1": {"note": context_note}} if context_note else {},
        "experiments": [{"experiment_id": "exp1", "datasets": [{"dataset_id": d} for d in datasets]}],
        "claims": [{"claim_id": f"{paper_id}.c1", "stored": {"locator": {"quote": claim_text}}}],
    }


def test_dataset_ids_seen_matches_legacy_and_scales_linearly() -> None:
    entries = [
        _make_entry_for_seen("P1", ["GSE100", "E-MTAB-1234", "10.5281/zenodo.99", "DS_1", "gse200", "---"]),
        _make_entry_for_seen(
            "P2",
            ["GSE200"],
            # Exact matches in different cases + compound punctuation + boundaries that must NOT match.
            claim_text="Reanalysed gse100 and e-mtab-1234; ignored myGSE100, GSE100x, GSE100_sub, E-MTAB-12345.",
            context_note="Also saw 10.5281/ZENODO.99 and ds_1.",
            model_note="Has separator --- here.",
        ),
        _make_entry_for_seen("P3", [], claim_text="Mentions \u0130stanbul, \u017fample, \u212aelvin and GSE200."),
        _make_entry_for_seen("P4", [], claim_text="Nothing matches any dataset identifier."),
    ]
    assert dataset_ids_seen(entries) == _legacy_dataset_ids_seen(entries)
    assert dataset_ids_seen([_make_entry_for_seen("P0", [])]) == {"P0": []}

    # Linear-time check on 1,000 entries (~6 KB each, mix of simple and shared-prefix compound dataset IDs).
    filler = "background context token " * 250
    synth = [
        _make_entry_for_seen(
            f"PMC{i:06d}",
            [f"GSE{900000 + i}", f"DATASET-{i:04d}"],
            claim_text=f"{filler} cross-ref GSE{900000 + ((i + 1) % 1000)} and DATASET-{(i + 2) % 1000:04d}",
        )
        for i in range(1000)
    ]
    t0 = time.perf_counter()
    res_100 = dataset_ids_seen(synth[:100])
    dt_100 = time.perf_counter() - t0
    t1 = time.perf_counter()
    res_1000 = dataset_ids_seen(synth)
    dt_1000 = time.perf_counter() - t1

    assert len(res_100) == 100
    assert len(res_1000) == 1000
    assert "DATASET-0002" in res_1000["PMC000000"]
    assert "GSE900001" in res_1000["PMC000000"]
    assert dt_1000 < 2.0, f"dataset_ids_seen(1000) took {dt_1000:.2f}s (expected <2s)"
    assert dt_1000 < max(dt_100 * 25.0, 0.5)


def test_registry_memoisation_copy_isolation_bounds_and_close() -> None:
    fresh = Registry.load(REPO_ROOT)
    queries: list[str] = []
    fresh._db.set_trace_callback(queries.append)

    # First lookup hits SQLite; repeated lookups hit the cache with zero SQLite queries.
    g1 = fresh.get("ENSG00000165699")
    assert g1 is not None and g1["name"] == "TSC1"
    q_after_first = len(queries)
    assert q_after_first >= 1
    for _ in range(10):
        assert fresh.get("ENSG00000165699") == g1
    assert len(queries) == q_after_first

    # Missing IDs and taxa=False vs taxa=True keys are cached distinctly.
    assert fresh.get("ENSG99999999999") is None
    q_missing = len(queries)
    assert fresh.get("ENSG99999999999") is None
    assert len(queries) == q_missing

    assert fresh._db_get(HUMAN, taxa=False) is None
    t_true = fresh._db_get(HUMAN, taxa=True)
    assert t_true is not None and t_true["id"] == HUMAN
    q_taxa = len(queries)
    assert fresh._db_get(HUMAN, taxa=False) is None
    assert fresh._db_get(HUMAN, taxa=True) == t_true
    assert len(queries) == q_taxa

    # Returned dicts never leak mutations across callers (v1 term, seed term, and gene_table_taxa).
    mutated = fresh.get("ENSG00000165699")
    assert mutated is not None
    mutated["name"] = "MUTATED"
    mutated.setdefault("synonyms", []).append("LEAKED_SYN")
    assert fresh.get("ENSG00000165699")["name"] == "TSC1"
    assert "LEAKED_SYN" not in fresh.get("ENSG00000165699").get("synonyms", [])

    seed_id = next(iter(fresh._seed))
    s1 = fresh.get(seed_id)
    assert s1 is not None
    orig_seed_name = s1["name"]
    s1["name"] = "MUTATED_SEED"
    s1.setdefault("synonyms", []).append("LEAKED_SEED_SYN")
    s2 = fresh.get(seed_id)
    assert s2 is not None and s2["name"] == orig_seed_name
    assert "LEAKED_SEED_SYN" not in s2.get("synonyms", [])

    taxa_list = fresh.gene_table_taxa()
    taxa_orig = list(taxa_list)
    taxa_list.append("NCBITaxon:9999999")
    assert fresh.gene_table_taxa() == taxa_orig

    # Bounded LRU eviction works cleanly.
    fresh._db_get_cache.clear()
    fresh._LOOKUP_CACHE_MAXSIZE = 3
    for gid in ("ENSG00000165699", "ENSG00000103197", "ENSG00000141510", "ENSG00000012048", "ENSG00000146648"):
        fresh.get(gid)
    assert len(fresh._db_get_cache) <= 3

    # close() clears caches and closes the SQLite connection.
    fresh.close()
    assert len(fresh._db_get_cache) == 0
    assert len(fresh._get_cache) == 0
    assert fresh._gene_table_taxa_cache is None
    with pytest.raises(sqlite3.ProgrammingError):
        fresh.get("ENSG00000165699")


def test_claims_map_short_circuit_and_schema_defs_cache(reg: Registry) -> None:
    def row(cid: str, pid: str, ds_ids: list[str] | None, named_ds: list[str], entry_ds: list[str]) -> dict[str, Any]:
        return {
            "claim_id": cid,
            "paper_id": pid,
            "claim_key": json.dumps(["increases", ["n1", "n2"], "{}", None, []]),
            "subject_json": json.dumps({"kind": "gene", "id": "ENSG00000165699", "label": "TSC1"}),
            "predicate": "increases",
            "object_json": json.dumps({"kind": "disease", "id": DISEASE, "label": "tuberous sclerosis"}),
            "direction": "increase",
            "significance": "significant",
            "claim_type": "quantitative_result",
            "normalised": json.dumps([]),
            "dataset_ids": json.dumps(ds_ids) if ds_ids is not None else None,
            "named_dataset_ids": json.dumps(named_ds),
            "entry_dataset_ids": json.dumps(entry_ds),
        }

    # Mixed overlapping, different_paper_ids, and different_datasets pairs -> edge via different_datasets.
    rows_mixed = [
        row("P1.c01", "P1", None, [], []),
        row("P1.c02", "P1", ["GSE1"], ["GSE1"], ["GSE1"]),
        row("P2.c01", "P2", None, [], ["GSE1"]),
        row("P2.c02", "P2", ["GSE2"], ["GSE2"], ["GSE2"]),
    ]
    years = {"P1": 2024, "P2": 2025}
    mp = site.claims_map(rows_mixed, years, [], reg)
    assert mp["links"][0]["status"] == "edge"
    assert mp["links"][0]["independence_rule"] == "different_datasets"

    # Only different_paper_ids pairs qualify -> edge via different_paper_ids.
    rows_pid = [row("P1.c01", "P1", None, [], []), row("P2.c01", "P2", None, [], [])]
    mp_pid = site.claims_map(rows_pid, years, [], reg)
    assert mp_pid["links"][0]["status"] == "edge"
    assert mp_pid["links"][0]["independence_rule"] == "different_paper_ids"

    # Single-paper link -> claim (zero pair checks).
    rows_single = [row("P1.c01", "P1", ["GSE1"], ["GSE1"], ["GSE1"]), row("P1.c02", "P1", ["GSE2"], ["GSE2"], ["GSE2"])]
    mp_single = site.claims_map(rows_single, {"P1": 2024}, [], reg)
    assert mp_single["links"][0]["status"] == "claim"

    # Cached schema defs return fresh mutable copies and never corrupt cache.
    assoc = schema_v02.fixed_list("association_predicates")
    assoc_orig = list(assoc)
    assoc.append("MUTATED_PRED")
    assert schema_v02.fixed_list("association_predicates") == assoc_orig

    dirs = schema_v02.allowed_directions("increases")
    assert dirs is not None
    dirs_orig = set(dirs)
    dirs.add("MUTATED_DIR")
    assert schema_v02.allowed_directions("increases") == dirs_orig
    assert find_repo_root() == REPO_ROOT


def test_export_site_data_stored_papers_zero_exclusions(tmp_path: Path, views: Path, reg: Registry) -> None:
    # Contributors add papers through the gate, so the expected counts come from the folder, not fixed numbers.
    stored = sorted((REPO_ROOT / "papers").glob("*/*/paper.yaml"))
    claim_lists = [yaml.safe_load((p.parent / "claims.yaml").read_text(encoding="utf-8"))["claims"] for p in stored]
    n_claims = sum(len(cs) for cs in claim_lists)
    n_open_questions = sum(1 for cs in claim_lists for c in cs if site._is_open_question_item(c))
    n_scored_papers = sum(1 for cs in claim_lists if len(cs) == 0 or any(not site._is_open_question_item(c) for c in cs))
    n_bio_claims = sum(1 for cs in claim_lists for c in cs if not schema_v02.is_method_performance_claim(c))
    assert len(stored) >= 17

    out_dir = tmp_path / "export_stored"
    t0 = time.perf_counter()
    summary = site.export_site_data([DISEASE], REPO_ROOT / "papers", views, out_dir, reg=reg)
    elapsed = time.perf_counter() - t0

    points_doc = json.loads((out_dir / site.POINTS_FILE).read_text(encoding="utf-8"))
    assert summary["excluded_entries"] == []
    assert summary["counts"] == {"excluded_entries": 0, "legacy_entries_excluded": 0}
    assert summary["points"]["papers"] == n_scored_papers
    assert summary["points"]["claims"] == n_claims - n_open_questions
    assert sum(row.get("open_questions", 0) for row in points_doc["rows"]) == n_open_questions
    assert summary["claims_map"]["claims"] == n_bio_claims
    assert 0 < summary["claims_map"]["nodes"]
    assert 0 < summary["claims_map"]["links"] <= n_bio_claims
    assert elapsed < max(30.0, 0.03 * n_claims)


def test_export_site_data_counts_open_questions_separately_from_claims(tmp_path: Path, views: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers_oq"
    oq_claim = {
        "claim_id": "c02",
        "subject": {"kind": "gene", "id": SYNTH_GENE_A, "label": "FAKE_GENE_1"},
        "predicate": "differs_between",
        "object": {"kind": "disease", "id": DISEASE, "label": "tuberous sclerosis"},
        "direction": "not_stated",
        "context_id": "ctx1",
        "claim_type": "open_question",
        "asserted_strength": "associational",
        "author_certainty": "speculated",
        "backed_by": ["exp1"],
        "rests_on": "text",
        "locator": {"section": "Discussion", "quote": "Whether FAKE_GENE_1 alters tuberous sclerosis remains open."},
    }

    for paper_id, contributor, include_finding in (("PMC9900001", "fake_alice", True), ("PMC9900002", "fake_bob", False)):
        dest = _write_v02_entry(papers_root, paper_id, contributor=contributor)
        paper_doc = yaml.safe_load((dest / "paper.yaml").read_text(encoding="utf-8"))
        paper_doc["schema_version"] = "0.4"
        (dest / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")

        exp_doc = yaml.safe_load((dest / "experiments.yaml").read_text(encoding="utf-8"))
        exp_doc["schema_version"] = "0.4"
        (dest / "experiments.yaml").write_text(yaml.safe_dump(exp_doc, sort_keys=False), encoding="utf-8")

        claims_doc = yaml.safe_load((dest / "claims.yaml").read_text(encoding="utf-8"))
        claims_doc["schema_version"] = "0.4"
        claims_doc["claims"] = ([*claims_doc["claims"], oq_claim] if include_finding else [{**oq_claim, "claim_id": "c01"}])
        (dest / "claims.yaml").write_text(yaml.safe_dump(claims_doc, sort_keys=False), encoding="utf-8")

    out_dir = tmp_path / "export_oq"
    summary = site.export_site_data([DISEASE], papers_root, views, out_dir, reg=reg)
    points_doc = json.loads((out_dir / site.POINTS_FILE).read_text(encoding="utf-8"))
    by_user = {row["contributor"]: row for row in points_doc["rows"]}

    assert summary["excluded_entries"] == []
    assert summary["points"]["papers"] == 1
    assert summary["points"]["claims"] == 1
    assert sum(row.get("open_questions", 0) for row in points_doc["rows"]) == 2
    assert by_user["fake_alice"]["claims"] == 1
    assert by_user["fake_alice"]["open_questions"] == 1
    assert by_user["fake_bob"]["papers"] == 0
    assert by_user["fake_bob"]["claims"] == 0
    assert by_user["fake_bob"]["open_questions"] == 1
    assert summary["claims_map"]["claims"] == 3


def test_export_site_data_excludes_method_performance_from_claims_map(tmp_path: Path, views: Path, reg: Registry) -> None:
    fixture_papers = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.3" / "papers"
    claim_lists = [
        yaml.safe_load((p.parent / "claims.yaml").read_text(encoding="utf-8"))["claims"]
        for p in sorted(fixture_papers.glob("*/*/paper.yaml"))
    ]
    n_claims = sum(len(cs) for cs in claim_lists)
    n_bio_claims = sum(1 for cs in claim_lists for c in cs if not schema_v02.is_method_performance_claim(c))
    assert n_claims > n_bio_claims > 0

    summary = site.export_site_data([DISEASE], fixture_papers, views, tmp_path / "export_v03", reg=reg)
    assert summary["excluded_entries"] == []
    assert summary["points"]["claims"] == n_claims
    assert summary["claims_map"]["claims"] == n_bio_claims
    assert 0 < summary["claims_map"]["links"] <= n_bio_claims
