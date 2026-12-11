"""KAN-197: export scalability, content-addressed entry validation cache, and bounded map page HTML size."""

from __future__ import annotations

import importlib.metadata
import json
import math
import os
from pathlib import Path
import platform
import random
import shutil
import socket
import sqlite3
import sys
from typing import Any

import jsonschema
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(REPO_ROOT))

from a4b import cli, disease_view as dv, map_sqlite, normaliser, site  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, SYNTH_GENE_A, SYNTH_GENE_B, with_synth_ot_registry  # noqa: E402
import web.build as web_build  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def views(views_dir_uncombined: Path) -> Path:
    return views_dir_uncombined

from conftest import write_paper_entry


def _write_v02_entry(
    papers_root: Path,
    paper_id: str,
    *,
    contributor: str = "fake_alice",
    title: str | None = None,
    gene_id: str = SYNTH_GENE_A,
    gene_symbol: str = "SYNTH_GENE_A",
    n_claims: int = 2,
    dataset_ids: list[str] | None = None,
) -> Path:
    return write_paper_entry(
        papers_root, paper_id, n_claims=n_claims, contributor=contributor,
        title=title or f"FAKE scale study {paper_id}", gene_id=gene_id, gene_label=gene_symbol,
        dataset_ids=dataset_ids,
    )


def test_export_site_data_cache_bit_identical_and_no_abs_paths(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    _write_v02_entry(papers_root, "PMC9000001", contributor="fake_alice", gene_id=SYNTH_GENE_A, gene_symbol="SYNTH_GENE_A")
    _write_v02_entry(
        papers_root,
        "PMC9000002",
        contributor="fake_bob",
        gene_id=SYNTH_GENE_B,
        gene_symbol="SYNTH_GENE_B",
        dataset_ids=["FAKE_DS_1"],
    )

    out_nocache = tmp_path / "out_nocache"
    out_cold = tmp_path / "out_cold"
    out_warm = tmp_path / "out_warm"
    rel_cold = tmp_path / "rel_cold"
    rel_warm = tmp_path / "rel_warm"
    cache_dir = tmp_path / "entry_cache"

    site.export_site_data([DISEASE], papers_root, views, out_nocache, reg=reg)
    site.export_site_data([DISEASE], papers_root, views, out_cold, reg=reg, cache_dir=cache_dir, release_dir=rel_cold)

    def fail_validate(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("warm cached run must not invoke validate_entry_docs")

    def fail_v01_validate(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("warm cached run must not invoke load_and_validate")

    monkeypatch.setattr(normaliser, "validate_entry_docs", fail_validate)
    monkeypatch.setattr(dv, "load_and_validate", fail_v01_validate)
    site.export_site_data([DISEASE], papers_root, views, out_warm, reg=reg, cache_dir=cache_dir, release_dir=rel_warm)

    for fname in (
        f"{DISEASE.replace(':', '_')}.json",
        "claims_map.json",
        "points.json",
        "contributors.json",
        "index.json",
        "exclusions.csv",
        "review_exclusions.csv",
    ):
        raw_ref = (out_nocache / fname).read_text(encoding="utf-8")
        assert (out_cold / fname).read_text(encoding="utf-8") == raw_ref, f"cold mismatch on {fname}"
        assert (out_warm / fname).read_text(encoding="utf-8") == raw_ref, f"warm mismatch on {fname}"

    for rel_fname in ("a4b_map.sqlite.sha256", "map_release_meta.json"):
        assert (rel_warm / rel_fname).read_text(encoding="utf-8") == (rel_cold / rel_fname).read_text(encoding="utf-8")

    cache_files = sorted(p for p in cache_dir.rglob("*.json") if p.is_file())
    assert len(cache_files) == 2
    papers_root_str = str(papers_root.resolve())
    tmp_root_str = str(tmp_path.resolve())
    for cfile in cache_files:
        text = cfile.read_text(encoding="utf-8")
        assert papers_root_str not in text
        assert tmp_root_str not in text
        payload = json.loads(text)
        assert set(payload) == {"version", "key", "kind", "status"}
        assert payload["status"] == "valid"
        assert "FAKE scale study" not in text

    # Tampering cached JSON (while keeping key/version/status) never alters served output or metadata.
    tampered = json.loads(cache_files[0].read_text(encoding="utf-8"))
    tampered["extra_title"] = "TAMPERED title"
    cache_files[0].write_text(json.dumps(tampered), encoding="utf-8")
    loaded_after_tamper = site._load_site_entries(papers_root, reg, cache_dir=cache_dir)
    assert all(p["title"] != "TAMPERED title" for p in loaded_after_tamper["paper_docs"].values())


def test_entry_cache_invalidation_fail_closed_and_pruning(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    d1 = _write_v02_entry(papers_root, "PMC9000101", title="FAKE Original Title One")
    d2 = _write_v02_entry(papers_root, "PMC9000102", title="FAKE Original Title Two")
    d3 = _write_v02_entry(papers_root, "PMC9000103", title="FAKE Original Title Three")
    cache_dir = tmp_path / "cache"

    res1 = site.export_site_data([DISEASE], papers_root, views, tmp_path / "e1", reg=reg, cache_dir=cache_dir)
    assert res1["counts"]["excluded_entries"] == 0
    assert len(list(cache_dir.rglob("*.json"))) == 3

    # 1. Corrupt one cache JSON file -> falls back cleanly to live validation without failing.
    cache_files = sorted(p for p in cache_dir.rglob("*.json") if p.is_file())
    cache_files[0].write_text("{corrupt json", encoding="utf-8")
    res_corrupt = site.export_site_data([DISEASE], papers_root, views, tmp_path / "e_corrupt", reg=reg, cache_dir=cache_dir)
    assert res_corrupt["counts"]["excluded_entries"] == 0

    # 2. Edit d1 only -> only d1 invokes validate_entry_docs; d2 and d3 hit cache.
    p1_text = (d1 / "paper.yaml").read_text(encoding="utf-8").replace("FAKE Original Title One", "FAKE Updated Title One")
    (d1 / "paper.yaml").write_text(p1_text, encoding="utf-8")
    validated: list[str] = []
    orig_validate = normaliser.validate_entry_docs

    def tracking_validate(entry_docs: Any, *args: Any, **kwargs: Any) -> list[str]:
        validated.append(str(entry_docs["paper"]["paper_id"]))
        return orig_validate(entry_docs, *args, **kwargs)

    monkeypatch.setattr(normaliser, "validate_entry_docs", tracking_validate)
    out2 = tmp_path / "e2"
    site.export_site_data([DISEASE], papers_root, views, out2, reg=reg, cache_dir=cache_dir)
    assert validated == ["PMC9000101"]
    disease_doc = json.loads((out2 / f"{DISEASE.replace(':', '_')}.json").read_text(encoding="utf-8"))
    titles = {p["paper_id"]: p["title"] for p in disease_doc["papers"]}
    assert titles["PMC9000101"] == "FAKE Updated Title One"

    # 3. Break d2 -> must be excluded (never served stale) and never cached as failing.
    c2_doc = yaml.safe_load((d2 / "claims.yaml").read_text(encoding="utf-8"))
    c2_doc["claims"][0]["backed_by"] = ["nonexistent_exp"]
    (d2 / "claims.yaml").write_text(yaml.safe_dump(c2_doc, sort_keys=False), encoding="utf-8")
    validated.clear()
    out3 = tmp_path / "e3"
    res3 = site.export_site_data([DISEASE], papers_root, views, out3, reg=reg, cache_dir=cache_dir)
    assert res3["counts"]["excluded_entries"] == 1
    assert res3["excluded_entries"][0]["paper_id"] == "PMC9000102"
    assert "PMC9000102" in validated
    assert len(list(cache_dir.rglob("*.json"))) == 2

    # 4. Symlink an entry file (links.yaml) on cached d3 -> must be refused live, not served from cache.
    target_yaml = tmp_path / "outside.yaml"
    target_yaml.write_text("schema_version: '0.2'\npaper_id: PMC9000103\nlinks: []\n", encoding="utf-8")
    (d3 / "links.yaml").symlink_to(target_yaml)
    res4 = site.export_site_data([DISEASE], papers_root, views, tmp_path / "e4", reg=reg, cache_dir=cache_dir)
    assert res4["counts"]["excluded_entries"] == 2
    assert {x["paper_id"] for x in res4["excluded_entries"]} == {"PMC9000102", "PMC9000103"}

    # 5. Remove d2 and d3 folders -> stale cache entries are pruned to remaining active paper (d1).
    shutil.rmtree(d2)
    shutil.rmtree(d3)
    site.export_site_data([DISEASE], papers_root, views, tmp_path / "e5", reg=reg, cache_dir=cache_dir)
    remaining_cache = list(cache_dir.rglob("*.json"))
    assert len(remaining_cache) == 1

    # 6. Symlinked cache_dir is refused loudly.
    sym_cache = tmp_path / "sym_cache"
    sym_cache.symlink_to(tmp_path / "cache")
    with pytest.raises(ValueError, match="cache_dir"):
        site.export_site_data([DISEASE], papers_root, views, tmp_path / "e6", reg=reg, cache_dir=sym_cache)


def test_quadratic_bottlenecks_eliminated_and_parity_preserved(reg: Registry) -> None:
    # 1. _check_apart parity with O(N^2) oracle across varied & single-column layouts.
    keys = [f"k{i}" for i in range(1200)]
    pos_grid = {f"k{i}": (float(i * 25), float((i % 10) * 30), None) for i in range(1200)}
    site._check_apart(pos_grid, keys)

    # Single vertical column (identical x) at exact ROW_GAP spacing also succeeds, and catches overlap.
    col_keys = [f"c{i}" for i in range(1500)]
    col_pos = {f"c{i}": (4 * site.COLUMN_GAP, float(i) * site.DMIN, None) for i in range(1500)}
    site._check_apart(col_pos, col_keys)
    bad_col = {**col_pos, "c999": (4 * site.COLUMN_GAP, 998.0 * site.DMIN + 5.0, None)}
    with pytest.raises(ValueError, match="closer than"):
        site._check_apart(bad_col, col_keys)

    rng = random.Random(197)
    for _ in range(30):
        rk = [f"p{i}" for i in range(40)]
        rpos = {k: (rng.uniform(-120.0, 120.0), rng.uniform(-120.0, 120.0), None) for k in rk}
        oracle_bad = any(
            math.hypot(rpos[rk[i]][0] - rpos[rk[j]][0], rpos[rk[i]][1] - rpos[rk[j]][1]) < site.DMIN
            for i in range(len(rk))
            for j in range(i + 1, len(rk))
        )
        if oracle_bad:
            with pytest.raises(ValueError, match="closer than"):
                site._check_apart(rpos, rk)
        else:
            site._check_apart(rpos, rk)

    bad_pos = {**pos_grid, "k999": (pos_grid["k998"][0] + 10.0, pos_grid["k998"][1] + 5.0, None)}
    with pytest.raises(ValueError, match="closer than"):
        site._check_apart(bad_pos, keys)

    # 2. site_data with 500 claims on one gene + one paper completes quickly.
    claims_list = [f"PMC9009001.c{i:03d}" for i in range(500)]
    view_links = [
        {
            "claim_id": cid,
            "human_gene_id": SYNTH_GENE_A,
            "licence_layer": site.OPEN,
            "link_type": dv.OBSERVED,
            "grade": "same_gene",
            "status": "proposed",
            "direction": "increase",
            "significance": "not_reported",
            "assertion": {"source": "eva", "licence_layer": site.OPEN},
        }
        for cid in claims_list
    ]
    view = {
        "view": site.OPEN,
        "layers": [site.OPEN],
        "disease_id": DISEASE,
        "disease_name": "synthetic fixture condition A",
        "parts": {
            "genes_associated": {
                "rows": [
                    {
                        "gene_id": SYNTH_GENE_A,
                        "symbol": "SYNTH_GENE_A",
                        "edges": [
                            {
                                "source": "eva",
                                "licence_layer": site.OPEN,
                                "score": 0.9,
                                "relationship_type": "genetic_association",
                                "release": "2026.01",
                            }
                        ],
                        "linked_claims": [
                            {
                                "claim_id": cid,
                                "link_type": dv.OBSERVED,
                                "grade": "same_gene",
                                "status": "proposed",
                                "direction": "increase",
                                "significance": "not_reported",
                            }
                            for cid in claims_list
                        ],
                        "order_score": 0.9,
                        "order_source": "eva",
                    }
                ]
            },
            "drugs": {"rows": []},
            "genes_regulating": {"rows": []},
            "tissues_affected": {"rows": [], "studied_no_effect": []},
            "cell_types_affected": {"rows": [], "studied_no_effect": []},
        },
        "drugs_linked_without_target": [],
        "links": view_links,
        "claims_not_linked": [],
        "n_claims_linked": len(claims_list),
        "n_claims_recording_disease": len(claims_list),
        "n_papers": 1,
        "unresolved": {"tissue": [], "cell_type": []},
        "entry_problems": [],
    }
    papers = {
        "PMC9009001": {
            "title": "FAKE Big Claims Paper",
            "year": 2026,
            "journal": "FAKE Journal",
            "contributor": "fake_alice",
            "entry_rel": "papers/PMC9009/PMC9009001",
            "licence": "CC-BY-4.0",
            "access_status": "open_access_reuse",
            "retracted": False,
            "url": None,
            "contexts": {},
            "claims": {
                cid: {
                    "claim_id": cid,
                    "subject": {"type": "rna", "id": SYNTH_GENE_A},
                    "predicate": "differs_between",
                    "object": {"type": "disease", "id": DISEASE},
                    "direction": "increase",
                    "significance": "not_reported",
                    "claim_type": "qualitative_result",
                    "asserted_strength": "associational",
                    "author_certainty": "demonstrated",
                    "context_id": "ctx1",
                    "backed_by": ["exp1"],
                    "locator": {"section": "Results", "quote": None},
                }
                for cid in claims_list
            },
        }
    }
    sdata = site.site_data(view, None, papers, reg, site._Sources(site._source_table()))
    assert "read here (1)" in sdata["map"]["selection"]
    claim_edges = [ed for ed in sdata["map"]["edges"] if ed["kind"] == "claim"]
    assert len(claim_edges) == 1
    assert len(claim_edges[0]["claim_ids"]) == 500

    # 3. claims_map with 350 papers sharing one link (no dataset IDs, and shared dataset IDs) is sub-second.
    ckey = json.dumps(["differs_between", ["x", "y"], json.dumps({"taxon": HUMAN}), None, None], sort_keys=True)
    base_subj = json.dumps({"kind": "rna", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"})
    base_obj = json.dumps({"kind": "disease", "id": DISEASE, "label": "synthetic fixture condition A"})

    def make_rows(with_shared_ds: bool) -> tuple[list[dict[str, Any]], dict[str, int]]:
        rows = []
        years = {}
        ds_val = json.dumps(["FAKE_SHARED_DS"]) if with_shared_ds else None
        named_val = json.dumps(["FAKE_SHARED_DS"]) if with_shared_ds else "[]"
        entry_val = json.dumps(["FAKE_SHARED_DS"]) if with_shared_ds else "[]"
        for idx in range(350):
            pid = f"PMC901{idx:04d}"
            years[pid] = 2026
            rows.append(
                {
                    "claim_id": f"{pid}.c01",
                    "paper_id": pid,
                    "claim_key": ckey,
                    "subject_json": base_subj,
                    "object_json": base_obj,
                    "predicate": "differs_between",
                    "direction": "increase",
                    "significance": "not_reported",
                    "dataset_ids": ds_val,
                    "named_dataset_ids": named_val,
                    "entry_dataset_ids": entry_val,
                }
            )
        return rows, years

    rows_no_ds, years_no_ds = make_rows(False)
    cm_no_ds = site.claims_map(rows_no_ds, years_no_ds, [], reg)
    assert cm_no_ds["links"][0]["status"] == "edge"
    assert cm_no_ds["links"][0]["independence_rule"] == "different_paper_ids"

    rows_shared, years_shared = make_rows(True)
    cm_shared = site.claims_map(rows_shared, years_shared, [], reg)
    assert cm_shared["links"][0]["status"] == "claim"
    assert cm_shared["links"][0]["independence_rule"] == "different_datasets"


def test_map_page_html_bounded_under_500kb_at_large_paper_counts(tmp_path: Path, views: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    for idx in range(4):
        _write_v02_entry(papers_root, f"PMC902{idx:04d}", n_claims=1)
    exp_dir = tmp_path / "export"
    site.export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)

    # Inject a synthetic heavy claims_map.json (250 links x 40 papers x 10 claims) + 120 observed edges.
    nodes = [
        {
            "id": f"node_{i}",
            "key": f"GENE:{i:04d}",
            "kind": "gene",
            "kind_label": "gene",
            "label": f"FAKE_GENE_{i:04d}",
            "has_registry_id": True,
            "n_claims": 400,
            "n_papers": 40,
        }
        for i in range(60)
    ]
    heavy_papers = [
        {
            "paper_id": f"PMC903{p:04d}",
            "year": 2026,
            "dataset_ids": [f"FAKE_DS_{p}", f"FAKE_DS_{p}_2", f"FAKE_DS_{p}_3", f"FAKE_DS_{p}_4", f"FAKE_DS_{p}_5"],
            "claims": [
                {
                    "claim_id": f"PMC903{p:04d}.c{c:02d}",
                    "predicate": "differs_between",
                    "predicate_label": "differs between",
                    "direction": "increase",
                    "direction_label": "increase",
                    "significance": "not_reported",
                    "significance_label": "not reported",
                }
                for c in range(10)
            ],
        }
        for p in range(40)
    ]
    links = [
        {
            "key": f"link_{i:04d}",
            "source": nodes[i % 30]["id"],
            "target": nodes[30 + (i // 30)]["id"],
            "directed": False,
            "predicate_family": "associated_with",
            "predicate_family_label": "associated with",
            "context": {
                "taxon": HUMAN,
                "host_taxon": None,
                "disease": [DISEASE],
                "anatomy": [],
                "cell_type": [],
                "cell_line": None,
                "model": None,
                "delivery": [None, [], None, []],
            },
            "n_claims": 400,
            "n_papers": 40,
            "papers": heavy_papers,
            "directions": ["increase"],
            "directions_agree": True,
            "independence_rule": "different_datasets",
            "status": "edge",
        }
        for i in range(250)
    ]
    cm_doc = {
        "schema_version": "0.1",
        "independence_rules": {
            "different_datasets": "based on different dataset IDs",
            "different_paper_ids": "from different papers",
        },
        "authors": "Authors are not compared.",
        "counts": {
            "claims": 100000,
            "nodes": len(nodes),
            "links": len(links),
            "edge": len(links),
            "claim": 0,
            "links_by_independence_rule": {"different_datasets": len(links), "different_paper_ids": 0},
            "left_out": 0,
        },
        "nodes": nodes,
        "links": links,
        "left_out": [],
    }
    (exp_dir / "claims_map.json").write_text(json.dumps(cm_doc), encoding="utf-8")

    # Add 120 observed edges on the exported disease JSON.
    d_path = exp_dir / f"{DISEASE.replace(':', '_')}.json"
    d_doc = json.loads(d_path.read_text(encoding="utf-8"))
    base_obs = sum(1 for ed in d_doc["map"]["edges"] if ed.get("observed") is True)
    next_eid = len(d_doc["map"]["edges"]) + 10
    for j in range(120):
        d_doc["map"]["edges"].append(
            {
                "id": f"e{next_eid + j}",
                "kind": "claim",
                "kind_label": "Claim in paper",
                "layer": "open_core",
                "layer_label": "Open",
                "share_alike": False,
                "observed": True,
                "claim_ids": [f"PMC903{j:04d}.c{c:02d}" for c in range(25)],
                "source": d_doc["map"]["edges"][0]["source"],
                "target": d_doc["map"]["edges"][0]["target"],
            }
        )
    d_path.write_text(json.dumps(d_doc), encoding="utf-8")

    out_site = tmp_path / "dist"
    web_build.build_first_slice(
        export_dir=exp_dir,
        site_url="https://agents4bio.com",
        out_dir=out_site,
        repo_root=REPO_ROOT,
        papers_root=papers_root,
    )
    map_html = (out_site / "map" / "index.html").read_text(encoding="utf-8")
    home_html = (out_site / "index.html").read_text(encoding="utf-8")
    map_bytes = (out_site / "map" / "index.html").stat().st_size
    assert map_bytes < 512_000, f"map/index.html too large: {map_bytes} bytes"
    assert "Showing 2 of 40 papers" in map_html
    assert "(+2 more, see SQLite map)" in map_html
    assert "+ 8 more claims in SQLite map / Papers" in map_html
    assert "Independence rule:" in map_html
    assert f"Showing 40 of {base_obs + 120} observed disease links" in map_html
    assert "exported disease JSON files" in map_html
    assert "(+19 more in export JSON)" in map_html
    assert "#map-download" not in home_html


def test_cli_cache_dir_and_pages_workflow_wiring(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    _write_v02_entry(papers_root, "PMC9040001")
    out_dir = tmp_path / "cli_out"
    cache_dir = tmp_path / "cli_cache"
    monkeypatch.setattr(site.Registry, "load", classmethod(lambda cls, *a, **kw: reg))

    rc = cli.main(
        [
            "export-site-data",
            DISEASE,
            "--papers-root",
            str(papers_root),
            "--views-dir",
            str(views),
            "--out-dir",
            str(out_dir),
            "--cache-dir",
            str(cache_dir),
        ]
    )
    assert rc == 0
    assert (out_dir / "index.json").is_file()
    assert len(list(cache_dir.rglob("*.json"))) == 1

    pages_yml = (REPO_ROOT / ".github" / "workflows" / "pages.yml").read_text(encoding="utf-8")
    assert "_site_work/entry_cache" not in pages_yml
    assert "a4b-site-entry-cache-" not in pages_yml


def test_kan197_r2_cache_security_schema_version_and_loop_invariants(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Cache key sensitivity (1-byte same-length edit, rel_dir change, env versions/registry/schema/modules).
    papers_root = tmp_path / "papers"
    d = _write_v02_entry(papers_root, "PMC9050001", title="FAKE Scale Alpha A")
    fake_repo = tmp_path / "repo"
    shutil.copytree(REPO_ROOT / "src", fake_repo / "src", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(REPO_ROOT / "schema", fake_repo / "schema")
    (fake_repo / "registry").mkdir()
    shutil.copy2(REPO_ROOT / "registry" / "seed_terms.yaml", fake_repo / "registry" / "seed_terms.yaml")

    env0 = site._entry_cache_env_digest(fake_repo, reg)
    k0 = site._entry_cache_key(env0, "PMC9050/PMC9050001", d)
    k_rel = site._entry_cache_key(env0, "PMC9050/PMC9050001_renamed", d)
    assert k0 is not None and k_rel is not None and k0 != k_rel

    # Same-length 1-byte edit in paper.yaml changes key (not length-only).
    p_path = d / "paper.yaml"
    p_orig = p_path.read_text(encoding="utf-8")
    p_edit = p_orig.replace("FAKE Scale Alpha A", "FAKE Scale Alpha B")
    assert len(p_orig) == len(p_edit)
    p_path.write_text(p_edit, encoding="utf-8")
    assert site._entry_cache_key(env0, "PMC9050/PMC9050001", d) != k0
    p_path.write_text(p_orig, encoding="utf-8")

    # Module/registry/schema/seed changes invalidate env digest.
    reg_py = fake_repo / "src" / "a4b" / "registry.py"
    orig_reg_py = reg_py.read_text(encoding="utf-8")
    reg_py.write_text(orig_reg_py + "\n# change\n", encoding="utf-8")
    assert site._entry_cache_env_digest(fake_repo, reg) != env0
    reg_py.write_text(orig_reg_py, encoding="utf-8")

    schema_file = next((fake_repo / "schema").rglob("*.json"))
    orig_schema = schema_file.read_text(encoding="utf-8")
    schema_file.write_text(orig_schema + "\n", encoding="utf-8")
    assert site._entry_cache_env_digest(fake_repo, reg) != env0
    schema_file.write_text(orig_schema, encoding="utf-8")

    seed_file = fake_repo / "registry" / "seed_terms.yaml"
    orig_seed = seed_file.read_text(encoding="utf-8")
    seed_file.write_text(orig_seed + "\n", encoding="utf-8")
    assert site._entry_cache_env_digest(fake_repo, reg) != env0
    seed_file.write_text(orig_seed, encoding="utf-8")

    orig_sha = reg.v1_snapshot_sha256
    orig_seed_attr = getattr(reg, "_seed", None)
    try:
        object.__setattr__(reg, "v1_snapshot_sha256", "deadbeef")
        assert site._entry_cache_env_digest(fake_repo, reg) != env0
    finally:
        object.__setattr__(reg, "v1_snapshot_sha256", orig_sha)
    if isinstance(orig_seed_attr, dict):
        monkeypatch.setattr(reg, "_seed", {**orig_seed_attr, "_probe": 1})
        assert site._entry_cache_env_digest(fake_repo, reg) != env0
        monkeypatch.setattr(reg, "_seed", orig_seed_attr)

    with monkeypatch.context() as mp:
        mp.setattr(platform, "python_version", lambda: "3.99.0")
        assert site._entry_cache_env_digest(fake_repo, reg) != env0
    orig_meta_version = importlib.metadata.version
    with monkeypatch.context() as mp:
        mp.setattr(
            importlib.metadata,
            "version",
            lambda n: "999.0" if n == "referencing" else orig_meta_version(n),
        )
        assert site._entry_cache_env_digest(fake_repo, reg) != env0
    with monkeypatch.context() as mp:
        mp.setitem(jsonschema.__dict__, "__version__", "999.0")
        assert site._entry_cache_env_digest(fake_repo, reg) != env0

    # 2. Symlinked shard/cache file refused on read; invalid version/key/status ignored; non-UTF-8 folder works.
    cache_dir = tmp_path / "cache"
    res = site._load_site_entries(papers_root, reg, cache_dir=cache_dir)
    assert len(res["view_entries"]) == 1
    cfiles = list(cache_dir.rglob("*.json"))
    assert len(cfiles) == 1
    cfile = cfiles[0]
    shard = cfile.parent
    key_hex = cfile.stem
    assert site._read_entry_cache(cache_dir, cfile, key_hex) == "v02"
    assert site._read_entry_cache(cache_dir, cfile, "0" * 64) is None

    sym_file = tmp_path / "sym_entry.json"
    shutil.copy2(cfile, sym_file)
    cfile.unlink()
    cfile.symlink_to(sym_file)
    assert site._read_entry_cache(cache_dir, cfile, key_hex) is None
    cfile.unlink()
    shutil.copy2(sym_file, cfile)

    moved_shard = tmp_path / "moved_shard"
    shutil.move(str(shard), str(moved_shard))
    shard.symlink_to(moved_shard, target_is_directory=True)
    assert site._read_entry_cache(cache_dir, shard / f"{key_hex}.json", key_hex) is None
    shard.unlink()
    shutil.move(str(moved_shard), str(shard))

    # Blocked cache write never appends to excluded_entries or leaks paths.
    cfile.unlink()
    cfile.mkdir()
    blocked_res = site._load_site_entries(papers_root, reg, cache_dir=cache_dir)
    assert [e["paper_id"] for e in blocked_res["view_entries"]] == ["PMC9050001"]
    assert blocked_res["excluded_entries"] == []
    shutil.rmtree(cfile)

    # Non-UTF-8 subfolder works equally cached and uncached.
    odd_dir = papers_root / os.fsdecode(b"odd\xff")
    odd_dir.mkdir(parents=True)
    _write_v02_entry(odd_dir, "PMC9050002")
    plain_odd = site._load_site_entries(papers_root, reg)
    cached_odd = site._load_site_entries(papers_root, reg, cache_dir=cache_dir)
    assert sorted(e["paper_id"] for e in cached_odd["view_entries"]) == sorted(
        e["paper_id"] for e in plain_odd["view_entries"]
    )
    assert cached_odd["excluded_entries"] == plain_odd["excluded_entries"] == []

    # 3. Stored schema_version "0.2" preserved in a4b_map.sqlite, and v02_entries extras are actually used.
    exp_dir = tmp_path / "export_rel"
    rel_dir = tmp_path / "rel_out"
    site.export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg, release_dir=rel_dir)
    with sqlite3.connect(f"file:{rel_dir / 'a4b_map.sqlite'}?mode=ro", uri=True) as conn:
        sv = conn.execute("SELECT schema_version FROM papers WHERE paper_id = 'PMC9050001'").fetchone()
    assert sv == ("0.2",)

    # Using v02_entries without papers_root populates doi/pmid/pmcid/schema_version/access_status/license.
    rel_from_mem = tmp_path / "rel_from_mem"
    loaded_mem = site._load_site_entries(papers_root, reg)
    for ent in loaded_mem["v02_entries"]:
        if ent["paper_id"] == "PMC9050001":
            ent["paper"]["doi"] = "10.1234/mem-only"
    map_sqlite.build_map_sqlite_release(
        exp_dir,
        rel_from_mem,
        papers_root=None,
        repo_root=REPO_ROOT,
        reg=reg,
        v02_entries=loaded_mem["v02_entries"],
    )
    with sqlite3.connect(f"file:{rel_from_mem / 'a4b_map.sqlite'}?mode=ro", uri=True) as conn:
        row = conn.execute("SELECT doi, schema_version FROM papers WHERE paper_id = 'PMC9050001'").fetchone()
    assert row == ("10.1234/mem-only", "0.2")

    # 4. site_data loop invariants: observed vs non-observed claim edge separation, drawn_by_symbol, links_by_claim, layout tie-break.
    view_obs_pair = {
        "view": site.OPEN,
        "layers": [site.OPEN],
        "disease_id": DISEASE,
        "disease_name": "synthetic fixture condition A",
        "parts": {
            "genes_associated": {
                "rows": [
                    {
                        "gene_id": SYNTH_GENE_A,
                        "symbol": "SYNTH_SHARED",
                        "edges": [
                            {
                                "source": "eva",
                                "licence_layer": site.OPEN,
                                "score": 0.9,
                                "relationship_type": "genetic_association",
                                "release": "2026.01",
                            }
                        ],
                        "linked_claims": [
                            {
                                "claim_id": "PMC9060001.c01",
                                "link_type": "subject_perturbation",
                                "grade": "same_gene",
                                "status": "proposed",
                                "direction": "increase",
                                "significance": "not_reported",
                            },
                            {
                                "claim_id": "PMC9060001.c02",
                                "link_type": dv.OBSERVED,
                                "grade": "same_gene",
                                "status": "proposed",
                                "direction": "increase",
                                "significance": "not_reported",
                            },
                        ],
                        "order_score": 0.9,
                        "order_source": "eva",
                    },
                    {
                        "gene_id": SYNTH_GENE_B,
                        "symbol": "SYNTH_SHARED",
                        "edges": [
                            {
                                "source": "eva",
                                "licence_layer": site.OPEN,
                                "score": 0.5,
                                "relationship_type": "genetic_association",
                                "release": "2026.01",
                            }
                        ],
                        "linked_claims": [],
                        "order_score": 0.5,
                        "order_source": "eva",
                    },
                ]
            },
            "drugs": {"rows": []},
            "genes_regulating": {
                "rows": [
                    {
                        "object_id": "READOUT_1",
                        "object_name": "READOUT_1",
                        "object_type": "readout",
                        "perturbed_gene_id": SYNTH_GENE_A,
                        "perturbed_gene_name": "SYNTH_SHARED",
                        "perturbation_kind": "knockdown",
                        "disease_genes": ["SYNTH_SHARED"],
                        "gene_grades": ["same_gene"],
                        "predicate": "increases",
                        "direction": "increase",
                        "studied_no_effect": False,
                        "qualifiers": [],
                        "claim_ids": ["PMC9060001.c01"],
                        "licence_layer": site.OPEN,
                    }
                ]
            },
            "tissues_affected": {"rows": [], "studied_no_effect": []},
            "cell_types_affected": {"rows": [], "studied_no_effect": []},
        },
        "drugs_linked_without_target": [],
        "links": [
            {
                "claim_id": "PMC9060001.c01",
                "human_gene_id": SYNTH_GENE_A,
                "licence_layer": site.OPEN,
                "link_type": "subject_perturbation",
                "grade": "same_gene",
                "status": "proposed",
                "direction": "increase",
                "significance": "not_reported",
                "assertion": {"source": "eva", "licence_layer": site.OPEN},
            },
            {
                "claim_id": "PMC9060001.c01",
                "human_gene_id": SYNTH_GENE_A,
                "licence_layer": site.OPEN,
                "link_type": "subject_perturbation",
                "grade": "same_gene",
                "status": "proposed",
                "direction": "increase",
                "significance": "not_reported",
                "assertion": {"source": "orphanet", "licence_layer": site.OPEN},
            },
            {
                "claim_id": "PMC9060001.c02",
                "human_gene_id": SYNTH_GENE_A,
                "licence_layer": site.OPEN,
                "link_type": dv.OBSERVED,
                "grade": "same_gene",
                "status": "proposed",
                "direction": "increase",
                "significance": "not_reported",
                "assertion": {"source": "eva", "licence_layer": site.OPEN},
            },
        ],
        "claims_not_linked": [],
        "n_claims_linked": 2,
        "n_claims_recording_disease": 2,
        "n_papers": 1,
        "unresolved": {"tissue": [], "cell_type": []},
        "entry_problems": [],
    }
    papers_pair = {
        "PMC9060001": {
            "title": "FAKE Pair Study",
            "year": 2026,
            "journal": "FAKE Journal",
            "contributor": "fake_alice",
            "entry_rel": "papers/PMC9060/PMC9060001",
            "licence": "CC-BY-4.0",
            "access_status": "open_access_reuse",
            "retracted": False,
            "url": None,
            "contexts": {},
            "claims": {
                cid: {
                    "claim_id": cid,
                    "subject": {"type": "rna", "id": SYNTH_GENE_A},
                    "predicate": "differs_between",
                    "object": {"type": "disease", "id": DISEASE},
                    "direction": "increase",
                    "significance": "not_reported",
                    "claim_type": "qualitative_result",
                    "asserted_strength": "associational",
                    "author_certainty": "demonstrated",
                    "context_id": "ctx1",
                    "backed_by": ["exp1"],
                    "locator": {"section": "Results", "quote": None},
                }
                for cid in ("PMC9060001.c01", "PMC9060001.c02")
            },
        }
    }
    sources_obj = site._Sources(site._source_table())
    sdata_pair = site.site_data(view_obs_pair, None, papers_pair, reg, sources_obj)
    claim_edges_pair = [ed for ed in sdata_pair["map"]["edges"] if ed["kind"] == "claim"]
    # 1 regular paper->gene, 1 observed paper->gene, 1 gene(first symbol)->readout
    assert any(ed.get("observed") is True and ed["claim_ids"] == ["PMC9060001.c02"] for ed in claim_edges_pair)
    assert any(not ed.get("observed") and ed["claim_ids"] == ["PMC9060001.c01"] for ed in claim_edges_pair)
    assert "orphanet" in sources_obj.used
    gene_a_id = next(n["id"] for n in sdata_pair["map"]["nodes"] if n.get("ref", {}).get("gene_id") == SYNTH_GENE_A)
    readout_id = next(n["id"] for n in sdata_pair["map"]["nodes"] if n.get("ref", {}).get("readout_id") == "READOUT_1")
    assert any(ed["source"] == gene_a_id and ed["target"] == readout_id for ed in claim_edges_pair)
    # Tied desired y preserves original key order in layout_columns.
    tied_nodes = {"a": {"type": "gene"}, "b": {"type": "gene"}}
    tied_pos = site.layout_columns(tied_nodes, [], ["a", "b"])
    assert tied_pos["a"][1] < tied_pos["b"][1]

    # 5. claims_map signature preserves paper_id and seen datasets across same-direction claims.
    ckey = json.dumps(["differs_between", ["x", "y"], json.dumps({"taxon": HUMAN}), None, None], sort_keys=True)
    base_subj = json.dumps({"kind": "rna", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"})
    base_obj = json.dumps({"kind": "disease", "id": DISEASE, "label": "synthetic fixture condition A"})
    cm_sig = site.claims_map(
        [
            {
                "claim_id": "PMC9070001.c01",
                "paper_id": "PMC9070001",
                "claim_key": ckey,
                "subject_json": base_subj,
                "object_json": base_obj,
                "predicate": "differs_between",
                "direction": "increase",
                "significance": "not_reported",
                "dataset_ids": None,
                "named_dataset_ids": "[]",
                "entry_dataset_ids": json.dumps(["FAKE_SHARED"]),
            },
            {
                "claim_id": "PMC9070002.c01",
                "paper_id": "PMC9070002",
                "claim_key": ckey,
                "subject_json": base_subj,
                "object_json": base_obj,
                "predicate": "differs_between",
                "direction": "increase",
                "significance": "not_reported",
                "dataset_ids": json.dumps(["FAKE_SHARED"]),
                "named_dataset_ids": json.dumps(["FAKE_SHARED"]),
                "entry_dataset_ids": json.dumps(["FAKE_SHARED"]),
            },
        ],
        {"PMC9070001": 2026, "PMC9070002": 2026},
        [],
        reg,
    )
    assert cm_sig["links"][0]["status"] == "claim"
