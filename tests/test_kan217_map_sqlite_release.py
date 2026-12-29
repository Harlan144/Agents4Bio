"""KAN-217: downloadable open-core SQLite map release, pages.yml release job, UI cards, and docs."""

from __future__ import annotations

import copy
import getpass
import gzip
import hashlib
import json
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(REPO_ROOT))

from a4b import cli  # noqa: E402
from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.map_sqlite import (  # noqa: E402
    DATA_LICENSE_NOTE,
    MAP_RELEASE_META_FILENAME,
    MAP_SQLITE_FILENAME,
    MAP_SQLITE_GZ_FILENAME,
    MAP_SQLITE_GZ_SHA256_FILENAME,
    MAP_SQLITE_SHA256_FILENAME,
    _assert_no_private_strings,
    _open_core_sources,
    _resolve_build_commit,
    _runtime_forbidden_tokens,
    _utc_timestamp_iso,
    build_map_sqlite_release,
)
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    SYNTH_DISEASE,
    SYNTH_DISEASE_RAW,
    SYNTH_GENE_A,
    SYNTH_GENE_B,
    with_synth_ot_registry,
)
import web.build as web_build  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
DISEASE_JSON = f"{SYNTH_DISEASE_RAW}.json"
HUMAN = "NCBITaxon:9606"
PAGES_YML = REPO_ROOT / ".github" / "workflows" / "pages.yml"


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
    out = tmp_path_factory.mktemp("kan217_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=["open_core", "share_alike"])
    return out / "views"


def _write_v03_entry(
    papers_root: Path,
    paper_id: str,
    *,
    gene_label: str = "SYNTH_GENE_A",
    gene_id: str | None = SYNTH_GENE_A,
    contributor: str = "fake_contrib",
    title: str | None = None,
    with_method_perf: bool = False,
) -> Path:
    shard = paper_id[:7]
    dest = papers_root / shard / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.3", "paper_id": paper_id}
    paper_doc = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmid": "99990001",
        "pmcid": paper_id,
        "doi": f"10.1234/fake.{paper_id.lower()}",
        "title": title or f"FAKE study for {paper_id}",
        "year": 2026,
        "journal": "Journal of Synthetic Tests",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {
            "contributor": contributor,
            "agent": "fake-agent",
            "model": "fake-model",
        },
    }
    contexts = [
        {
            "context_id": "ctx1",
            "taxon": HUMAN,
            "anatomy": [{"kind": "anatomy", "label": "kidney", "id": "UBERON:0002113"}],
            "cell_type": [],
            "model_system": "human_in_vivo",
            "sex": "not_reported",
            "age_or_stage": "not_reported",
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
    subj: dict[str, Any] = {"kind": "rna", "label": gene_label}
    if gene_id is not None:
        subj["id"] = gene_id
    claims: list[dict[str, Any]] = [
        {
            "claim_id": "c01",
            "subject": subj,
            "predicate": "differs_between",
            "object": {"kind": "disease", "label": "synthetic fixture condition A", "id": DISEASE},
            "direction": "increase",
            "comparison": {"type": "two_group", "comparator": {"label": "FAKE_CONTROL"}},
            "context_id": "ctx1",
            "significance": "significant",
            "claim_type": "qualitative_result",
            "asserted_strength": "associational",
            "author_certainty": "demonstrated",
            "backed_by": ["exp1"],
            "rests_on": "text",
            "locator": {"section": "Results", "quote": f"FAKE quote for {paper_id}."},
        }
    ]
    if with_method_perf:
        claims.append(
            {
                "claim_id": "c02",
                "claim_kind": "method_performance",
                "method": {"kind": "method", "label": "FakeModel", "version": "1.0"},
                "comparator": {"kind": "method", "label": "BaselineModel"},
                "comparison_outcome": "outperforms",
                "task": {
                    "label": "disease classification",
                    "target_entity": {"kind": "disease", "label": "synthetic fixture condition A", "id": DISEASE},
                },
                "metrics": [
                    {
                        "name": "AUROC",
                        "higher_is_better": True,
                        "method_value": 0.91,
                        "comparator_value": 0.80,
                        "delta": 0.11,
                    }
                ],
                "significance": "significant",
                "evaluation_split": "held_out_external",
                "is_authors_own_method": True,
                "context_id": "ctx1",
                "backed_by": ["exp1"],
                "rests_on": "text",
                "locator": {"section": "Results", "quote": f"FakeModel achieved AUROC 0.91 in {paper_id}."},
            }
        )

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


def test_sqlite_map_bundle_counts_indexes_license_and_privacy(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_v03_entry(papers_root, "PMC0000981", contributor="alice_gh", with_method_perf=True)
    e2 = _write_v03_entry(
        papers_root,
        "PMC0000982",
        gene_label="SYNTH_GENE_B",
        gene_id=SYNTH_GENE_B,
        contributor="bob_gh",
    )
    for entry_dir in (e1, e2):
        assert validate_entry(entry_dir, reg=reg) == []

    exp_dir = tmp_path / "export"
    rel_dir = tmp_path / "release"
    summary = export_site_data(
        [DISEASE],
        papers_root,
        views,
        exp_dir,
        reg=reg,
        release_dir=rel_dir,
        github_repo="Harlan144/Agents4Bio",
    )
    assert "map_release" in summary

    db_path = rel_dir / MAP_SQLITE_FILENAME
    sha_path = rel_dir / MAP_SQLITE_SHA256_FILENAME
    gz_path = rel_dir / MAP_SQLITE_GZ_FILENAME
    gz_sha_path = rel_dir / MAP_SQLITE_GZ_SHA256_FILENAME
    lic_path = rel_dir / "LICENSE-DATA.md"
    meta_path = rel_dir / MAP_RELEASE_META_FILENAME

    assert db_path.is_file()
    assert sha_path.is_file()
    assert gz_path.is_file()
    assert gz_sha_path.is_file()
    assert lic_path.is_file()
    assert meta_path.is_file()

    # SHA-256 file format and exact digest
    actual_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
    sha_text = sha_path.read_text(encoding="utf-8")
    assert sha_text == f"{actual_sha}  {MAP_SQLITE_FILENAME}\n"

    actual_gz_sha = hashlib.sha256(gz_path.read_bytes()).hexdigest()
    gz_sha_text = gz_sha_path.read_text(encoding="utf-8")
    assert gz_sha_text == f"{actual_gz_sha}  {MAP_SQLITE_GZ_FILENAME}\n"
    assert gzip.decompress(gz_path.read_bytes()) == db_path.read_bytes()

    # LICENSE-DATA.md copied verbatim
    assert lic_path.read_bytes() == (REPO_ROOT / "LICENSE-DATA.md").read_bytes()

    # Export JSONs vs SQLite counts and metadata JSON
    cm_doc = json.loads((exp_dir / "claims_map.json").read_text(encoding="utf-8"))
    d_doc = json.loads((exp_dir / DISEASE_JSON).read_text(encoding="utf-8"))
    meta_doc = json.loads(meta_path.read_text(encoding="utf-8"))

    assert meta_doc["filename"] == MAP_SQLITE_FILENAME
    assert meta_doc["sha256"] == actual_sha
    assert meta_doc["size_bytes"] == db_path.stat().st_size
    assert meta_doc["gz_filename"] == MAP_SQLITE_GZ_FILENAME
    assert meta_doc["gz_sha256_filename"] == MAP_SQLITE_GZ_SHA256_FILENAME
    assert meta_doc["gz_sha256"] == actual_gz_sha
    assert meta_doc["gz_size_bytes"] == gz_path.stat().st_size
    assert meta_doc["paper_count"] == len(d_doc["papers"]) == 2
    assert meta_doc["claim_count"] == cm_doc["counts"]["claims"] == 2
    assert meta_doc["node_count"] == cm_doc["counts"]["nodes"] == 3
    assert meta_doc["link_count"] == cm_doc["counts"]["links"] == 2
    assert meta_doc["method_performance_claim_count"] == 1
    assert meta_doc["download_url"] == "https://github.com/Harlan144/Agents4Bio/releases/download/map-latest/a4b_map.sqlite.gz"
    assert meta_doc["sha256_url"] == "https://github.com/Harlan144/Agents4Bio/releases/download/map-latest/a4b_map.sqlite.gz.sha256"
    assert meta_doc["release_tag"] == "map-latest"

    conn = sqlite3.connect(db_path)
    try:
        meta_row = conn.execute(
            "SELECT schema_version, built_at, build_commit, paper_count, claim_count, node_count, link_count, license FROM meta"
        ).fetchone()
        assert meta_row is not None
        assert meta_row[3] == cm_doc["counts"]["claims"] or meta_row[3] == 2
        assert (meta_row[3], meta_row[4], meta_row[5], meta_row[6]) == (
            len(d_doc["papers"]),
            cm_doc["counts"]["claims"],
            cm_doc["counts"]["nodes"],
            cm_doc["counts"]["links"],
        )
        assert meta_row[7] == DATA_LICENSE_NOTE

        assert conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == cm_doc["counts"]["claims"]
        assert conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] == cm_doc["counts"]["nodes"]
        assert conn.execute("SELECT COUNT(*) FROM links").fetchone()[0] == cm_doc["counts"]["links"]
        assert conn.execute("SELECT COUNT(*) FROM method_performance_claims").fetchone()[0] == 1

        # Biological claims table stays purely biological; method_performance claims are separate
        claim_kinds = {r[0] for r in conn.execute("SELECT DISTINCT claim_kind FROM claims")}
        assert claim_kinds == {"biological"}

        # Only registry terms used by the map are in nodes (no full 605 MB registry dump)
        assert conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] < 50
        node_ids = {r[0] for r in conn.execute("SELECT node_id FROM nodes")}
        assert node_ids == {n["id"] for n in cm_doc["nodes"]}

        # Only open_core derived Open Targets rows are included
        ot_layers = {r[0] for r in conn.execute("SELECT DISTINCT licence_layer FROM open_targets_derived")}
        assert ot_layers == {"open_core"}
        ot_sources = {r[0] for r in conn.execute("SELECT DISTINCT source FROM open_targets_derived")}
        assert "chembl" not in ot_sources
        assert "genomics_england" not in ot_sources

        # Expected indexes exist
        idx_names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        for expected_idx in (
            "idx_claims_subject",
            "idx_claims_object",
            "idx_claims_paper",
            "idx_claims_link_key",
            "idx_links_source",
            "idx_links_target",
            "idx_nodes_label",
        ):
            assert expected_idx in idx_names
        eqp = " ".join(
            str(r[3])
            for r in conn.execute("EXPLAIN QUERY PLAN SELECT claim_id FROM claims WHERE link_key = 'k1'")
        )
        assert "idx_claims_link_key" in eqp

        # No absolute paths or runtime username/hostname anywhere in SQLite or metadata JSON
        current_user = getpass.getuser()
        current_host = socket.gethostname()
        dumped_strings: list[str] = [meta_path.read_text(encoding="utf-8")]
        for (tbl,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            for row in conn.execute(f"SELECT * FROM {tbl}"):
                for val in row:
                    if isinstance(val, str):
                        dumped_strings.append(val)
        combined = "\n".join(dumped_strings)
        assert not re.search(r"/+(?:home|Users|var|etc|opt|mnt)/", combined)
        assert "/n/" not in combined
        if len(current_user) >= 4 and current_user not in {"runner", "root", "user"}:
            assert current_user not in combined
        if len(current_host) >= 4 and current_host != "localhost":
            assert current_host not in combined
    finally:
        conn.close()


def test_sqlite_builder_cli_and_refusals(tmp_path: Path, views: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_v03_entry(papers_root, "PMC0000983", with_method_perf=True)
    assert validate_entry(e1, reg=reg) == []

    # Share-alike export must be refused for SQLite release
    exp_sa = tmp_path / "export_sa"
    export_site_data([DISEASE], papers_root, views, exp_sa, include_share_alike=True, reg=reg)
    with pytest.raises(ValueError, match="only open_core data"):
        build_map_sqlite_release(exp_sa, tmp_path / "rel_sa")

    # Open export + standalone CLI build-map-sqlite
    exp_open = tmp_path / "export_open"
    export_site_data([DISEASE], papers_root, views, exp_open, include_share_alike=False, reg=reg)
    rel_cli = tmp_path / "rel_cli"
    rc = cli.main(
        [
            "build-map-sqlite",
            "--export-dir",
            str(exp_open),
            "--release-dir",
            str(rel_cli),
            "--papers-root",
            str(papers_root),
            "--built-at",
            "2026-12-05T12:00:00Z",
            "--build-commit",
            "66fb017",
        ]
    )
    assert rc == 0
    assert (rel_cli / MAP_SQLITE_FILENAME).is_file()
    meta_cli = json.loads((rel_cli / MAP_RELEASE_META_FILENAME).read_text(encoding="utf-8"))
    assert meta_cli["built_at"] == "2026-12-05T12:00:00Z"
    assert meta_cli["build_commit"] == "66fb017"
    assert meta_cli["method_performance_claim_count"] == 1

    # export_site_data with both include_share_alike=True and release_dir must fail loudly
    with pytest.raises(ValueError, match="open_core only"):
        export_site_data([DISEASE], papers_root, views, tmp_path / "exp_sa_rel", include_share_alike=True, reg=reg, release_dir=tmp_path / "rel_sa_rel")

    # Symlink release_dir must be refused
    sym_target = tmp_path / "sym_target"
    sym_target.mkdir()
    sym_rel = tmp_path / "sym_rel"
    sym_rel.symlink_to(sym_target)
    with pytest.raises(ValueError, match="symlink"):
        build_map_sqlite_release(exp_open, sym_rel, reg=reg)

    # Privacy/safety checks across papers, nodes, links, claims, open_targets_derived, entry_rel, demo, email, and runtime account token
    cluster_leak = "Study from " + "/" + "n" + "/" + "groups" + "/lab/file"
    home_leak = "Study in " + "/" + "home/" + "some" + "one/data"
    win_leak = "Study in C:" + "\\Users\\" + "some" + "one\\data"
    file_leak = "file:" + "///home/" + "some" + "one"

    for leak_tag, leak_val in (("cluster", cluster_leak), ("home", home_leak), ("win", win_leak)):
        exp_leak_p = tmp_path / f"export_leak_p_{leak_tag}"
        shutil.copytree(exp_open, exp_leak_p)
        d_file = exp_leak_p / DISEASE_JSON
        d_doc = json.loads(d_file.read_text(encoding="utf-8"))
        d_doc["papers"][0]["title"] = leak_val
        d_file.write_text(json.dumps(d_doc), encoding="utf-8")
        with pytest.raises(ValueError, match="private filesystem path"):
            build_map_sqlite_release(exp_leak_p, tmp_path / f"rel_leak_p_{leak_tag}", reg=reg)

    for leak_tag, leak_val in (("cluster", cluster_leak), ("file", file_leak)):
        exp_leak_n = tmp_path / f"export_leak_n_{leak_tag}"
        shutil.copytree(exp_open, exp_leak_n)
        cm_file = exp_leak_n / "claims_map.json"
        cm_doc = json.loads(cm_file.read_text(encoding="utf-8"))
        cm_doc["nodes"][0]["label"] = leak_val
        cm_file.write_text(json.dumps(cm_doc), encoding="utf-8")
        with pytest.raises(ValueError, match="private filesystem path"):
            build_map_sqlite_release(exp_leak_n, tmp_path / f"rel_leak_n_{leak_tag}", reg=reg)

    exp_leak_l = tmp_path / "export_leak_l"
    shutil.copytree(exp_open, exp_leak_l)
    cm_l_file = exp_leak_l / "claims_map.json"
    cm_l_doc = json.loads(cm_l_file.read_text(encoding="utf-8"))
    cm_l_doc["links"][0]["context"]["note"] = cluster_leak
    cm_l_file.write_text(json.dumps(cm_l_doc), encoding="utf-8")
    with pytest.raises(ValueError, match="private filesystem path"):
        build_map_sqlite_release(exp_leak_l, tmp_path / "rel_leak_l", reg=reg)

    exp_leak_c = tmp_path / "export_leak_c"
    shutil.copytree(exp_open, exp_leak_c)
    cm_c_file = exp_leak_c / "claims_map.json"
    cm_c_doc = json.loads(cm_c_file.read_text(encoding="utf-8"))
    cm_c_doc["links"][0]["papers"][0]["claims"][0]["significance_label"] = cluster_leak
    cm_c_file.write_text(json.dumps(cm_c_doc), encoding="utf-8")
    with pytest.raises(ValueError, match="claims\\["):
        build_map_sqlite_release(exp_leak_c, tmp_path / "rel_leak_c", reg=reg)

    exp_leak_ot = tmp_path / "export_leak_ot"
    shutil.copytree(exp_open, exp_leak_ot)
    d_ot = json.loads((exp_leak_ot / DISEASE_JSON).read_text(encoding="utf-8"))
    open_gene = next(g for g in d_ot["genes"] if g.get("in_open_sources"))
    open_gene["symbol"] = cluster_leak
    (exp_leak_ot / DISEASE_JSON).write_text(json.dumps(d_ot), encoding="utf-8")
    with pytest.raises(ValueError, match="open_targets_derived\\["):
        build_map_sqlite_release(exp_leak_ot, tmp_path / "rel_leak_ot", reg=reg)

    exp_email = tmp_path / "export_email"
    shutil.copytree(exp_open, exp_email)
    d_email = json.loads((exp_email / DISEASE_JSON).read_text(encoding="utf-8"))
    d_email["papers"][0]["contributor"] = "alice" + "@" + "example.org"
    (exp_email / DISEASE_JSON).write_text(json.dumps(d_email), encoding="utf-8")
    with pytest.raises(ValueError, match="private filesystem path or identifier leaked"):
        build_map_sqlite_release(exp_email, tmp_path / "rel_email", reg=reg)

    exp_bad_ctrl = tmp_path / "export_bad_ctrl"
    shutil.copytree(exp_open, exp_bad_ctrl)
    d_ctrl = json.loads((exp_bad_ctrl / DISEASE_JSON).read_text(encoding="utf-8"))
    d_ctrl["papers"][0]["contributor"] = "bad\x00user"
    (exp_bad_ctrl / DISEASE_JSON).write_text(json.dumps(d_ctrl), encoding="utf-8")
    with pytest.raises(ValueError, match="unsafe contributor handle"):
        build_map_sqlite_release(exp_bad_ctrl, tmp_path / "rel_bad_ctrl", reg=reg)

    exp_entry_rel = tmp_path / "export_entry_rel"
    shutil.copytree(exp_open, exp_entry_rel)
    d_rel = json.loads((exp_entry_rel / DISEASE_JSON).read_text(encoding="utf-8"))
    d_rel["papers"][0]["entry_rel"] = "../outside/bad"
    (exp_entry_rel / DISEASE_JSON).write_text(json.dumps(d_rel), encoding="utf-8")
    with pytest.raises(ValueError, match="unsafe entry_rel"):
        build_map_sqlite_release(exp_entry_rel, tmp_path / "rel_entry_rel", reg=reg)

    exp_demo = tmp_path / "export_demo"
    shutil.copytree(exp_open, exp_demo)
    d_demo = json.loads((exp_demo / DISEASE_JSON).read_text(encoding="utf-8"))
    d_demo["papers"][0]["paper_id"] = "PMC0000001"
    (exp_demo / DISEASE_JSON).write_text(json.dumps(d_demo), encoding="utf-8")
    with pytest.raises(ValueError, match="demo paper"):
        build_map_sqlite_release(exp_demo, tmp_path / "rel_demo", reg=reg)

    # Runtime account token leak must be caught even without filesystem path prefix
    exp_tok = tmp_path / "export_tok"
    shutil.copytree(exp_open, exp_tok)
    d_tok = json.loads((exp_tok / DISEASE_JSON).read_text(encoding="utf-8"))
    acct_tok = "xtestacct99"
    d_tok["papers"][0]["title"] = f"Sample by {acct_tok}"
    (exp_tok / DISEASE_JSON).write_text(json.dumps(d_tok), encoding="utf-8")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("USER", acct_tok)
        with pytest.raises(ValueError, match="local account/host"):
            build_map_sqlite_release(exp_tok, tmp_path / "rel_tok", reg=reg)

    # Fail loudly when neither .git nor SOURCE_DATE_EPOCH / GITHUB_SHA is available
    no_git = tmp_path / "no_git_dir"
    no_git.mkdir()
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("SOURCE_DATE_EPOCH", raising=False)
        mp.delenv("GITHUB_SHA", raising=False)
        with pytest.raises(ValueError, match="deterministic built_at"):
            _utc_timestamp_iso(None, no_git)
        with pytest.raises(ValueError, match="build_commit"):
            _resolve_build_commit(no_git, None)


def test_gate_accepted_contributor_and_labels_build_and_deterministic_sha(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    """B1 + determinism: gate-accepted text (including Fable R2 parity set) builds cleanly and deterministically."""
    papers_root = tmp_path / "papers"
    cases = [
        ("PMC0000991", "Jane Doe", "cells grown per (/opt/protocol", None, "Study in /opt/protocol"),
        ("PMC0000992", "@janedoe", "sorted cells /tmp/run1", None, "Study in /tmp/run1"),
        ("PMC0000993", "lab/jane", "SYNTH_GENE_A", SYNTH_GENE_A, None),
        ("PMC0000995", "jane@users.noreply.github.com", "data at /home/user/run1", None, "data at /home/user/run1"),
        ("PMC0000996", "git@github.com", "built on /home/runner/work", None, "built on /home/runner/work"),
        ("PMC0000997", "user@example.com", "see /home/page", None, "see /home/page"),
        ("PMC0000998", "/home/user", "https://example.org/?f=/home/jane", None, "https://example.org/?f=/home/jane"),
        ("PMC0000999", "Jane Doe", "https://example.org:/Users/jane", None, "https://example.org:/Users/jane"),
        ("PMC0001000", "@janedoe", "https://example.org/a=/home/jane/x", None, "https://example.org/a=/home/jane/x"),
        ("PMC0001001", "lab/jane", "SYNTH_GENE_A", SYNTH_GENE_A, "GET " + "/ho" + "me/jane"),
    ]
    for pid, contrib, label, gid, title in cases:
        e_dir = _write_v03_entry(
            papers_root,
            pid,
            gene_label=label,
            gene_id=gid,
            contributor=contrib,
            title=title,
        )
        assert validate_entry(e_dir, reg=reg) == []

    exp_dir = tmp_path / "export_b1"
    rel1 = tmp_path / "rel1"
    rel2 = tmp_path / "rel2"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg, release_dir=rel1)
    time.sleep(1.1)
    m2 = build_map_sqlite_release(exp_dir, rel2, papers_root=papers_root, repo_root=REPO_ROOT, reg=reg)
    m1 = json.loads((rel1 / MAP_RELEASE_META_FILENAME).read_text(encoding="utf-8"))
    assert m1["paper_count"] == len(cases)
    assert m1["built_at"] == m2["built_at"]
    assert m1["sha256"] == m2["sha256"]

    conn = sqlite3.connect(rel1 / MAP_SQLITE_FILENAME)
    try:
        handles = {r[0] for r in conn.execute("SELECT contributor_handle FROM papers")}
        assert handles == {c[1] for c in cases}
    finally:
        conn.close()


def test_runtime_forbidden_tokens_skips_generic_home_allows_runner_blocks_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GitHub Actions HOME=/home/runner is exempt just like USER=runner; personal homes still block."""
    runner_home = "/ho" + "me/runner"
    monkeypatch.setenv("HOME", runner_home)
    monkeypatch.setenv("USER", "runner")
    monkeypatch.setenv("LOGNAME", "runner")
    tokens = _runtime_forbidden_tokens()
    assert runner_home not in tokens
    _assert_no_private_strings("built on " + runner_home + "/work", "papers[PMC0000996][1]", extra_tokens=tokens)

    priv_home = "/ho" + "me/alice_private"
    monkeypatch.setenv("HOME", priv_home)
    priv_tokens = _runtime_forbidden_tokens()
    assert priv_home in priv_tokens
    with pytest.raises(ValueError, match="local home path leaked"):
        _assert_no_private_strings(
            "built at " + priv_home + "/proj",
            "papers[PMC0000996][1]",
            extra_tokens=priv_tokens,
            leak_matcher=lambda *_a: None,
        )


def test_runtime_forbidden_tokens_skips_plain_word_hostname_keeps_structured_hostnames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plain alphabetic hostnames collide with biology terms; structured hostnames remain blocked."""
    monkeypatch.setenv("USER", "runner")
    monkeypatch.setenv("LOGNAME", "runner")
    monkeypatch.setenv("HOME", "/ho" + "me/runner")
    monkeypatch.setattr(getpass, "getuser", lambda: "runner")

    monkeypatch.setattr(socket, "gethostname", lambda: "atlas")
    tokens = _runtime_forbidden_tokens()
    assert "atlas" not in tokens
    _assert_no_private_strings(
        "Human Cell Atlas study",
        "papers[PMC0000997][1]",
        extra_tokens=tokens,
        leak_matcher=lambda *_a: None,
    )

    monkeypatch.setattr(socket, "gethostname", lambda: "helix.example.org")
    tokens = _runtime_forbidden_tokens()
    assert "helix.example.org" in tokens
    assert "helix" not in tokens
    _assert_no_private_strings(
        "DNA helix stability",
        "papers[PMC0000997][1]",
        extra_tokens=tokens,
        leak_matcher=lambda *_a: None,
    )
    with pytest.raises(ValueError, match="local account/host identifier"):
        _assert_no_private_strings(
            "built on helix.example.org",
            "papers[PMC0000997][1]",
            extra_tokens=tokens,
            leak_matcher=lambda *_a: None,
        )

    monkeypatch.setattr(socket, "gethostname", lambda: "node-01.example.org")
    tokens = _runtime_forbidden_tokens()
    assert "node-01.example.org" in tokens
    assert "node-01" in tokens
    with pytest.raises(ValueError, match="local account/host identifier"):
        _assert_no_private_strings(
            "built on node-01",
            "papers[PMC0000997][1]",
            extra_tokens=tokens,
            leak_matcher=lambda *_a: None,
        )


def test_open_targets_licence_guards_fail_closed_on_restricted_share_alike_and_unknown(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    """B3: kill surviving licence/layer mutants in map_sqlite.py."""
    assert _open_core_sources(REPO_ROOT)["open_targets"]["licence_layer"] == "open_core"

    papers_root = tmp_path / "papers"
    e1 = _write_v03_entry(papers_root, "PMC0000994")
    assert validate_entry(e1, reg=reg) == []
    exp_open = tmp_path / "export_open"
    export_site_data([DISEASE], papers_root, views, exp_open, include_share_alike=False, reg=reg)
    base_d = json.loads((exp_open / DISEASE_JSON).read_text(encoding="utf-8"))
    assert base_d["genes"] and base_d["drugs"]

    def _run_tampered_disease(mutator: Any, match: str) -> None:
        exp_t = tmp_path / f"exp_t_{abs(hash(match))}_{time.monotonic_ns()}"
        shutil.copytree(exp_open, exp_t)
        doc = copy.deepcopy(base_d)
        mutator(doc)
        (exp_t / DISEASE_JSON).write_text(json.dumps(doc), encoding="utf-8")
        with pytest.raises(ValueError, match=match):
            build_map_sqlite_release(exp_t, exp_t.parent / f"rel_{exp_t.name}", reg=reg)

    # 1. Disease doc claiming share_alike even if index.json says open_core
    def _set_doc_sa(doc: dict[str, Any]) -> None:
        doc["build"] = {"layers": ["open_core", "share_alike"], "share_alike": True}

    _run_tampered_disease(_set_doc_sa, "non-open layers")

    # 2. Gene source with non-open layer
    def _gene_bad_layer(doc: dict[str, Any]) -> None:
        doc["genes"][0]["in_open_sources"] = True
        doc["genes"][0]["sources"][0]["layer"] = "share_alike"

    _run_tampered_disease(_gene_bad_layer, "non-open source row")

    # 3. Gene source listed as restricted in open_targets_sources.tsv even if row claims open_core
    def _gene_restricted_src(doc: dict[str, Any]) -> None:
        doc["genes"][0]["in_open_sources"] = True
        doc["genes"][0]["sources"][0]["source"] = "genomics_england"
        doc["genes"][0]["sources"][0]["layer"] = "open_core"

    _run_tampered_disease(_gene_restricted_src, "restricted/non-open source")

    # 4. Gene source missing from open_targets_sources.tsv (fail closed)
    def _gene_unknown_src(doc: dict[str, Any]) -> None:
        doc["genes"][0]["in_open_sources"] = True
        doc["genes"][0]["sources"][0]["source"] = "unknown_mystery_source"
        doc["genes"][0]["sources"][0]["layer"] = "open_core"

    _run_tampered_disease(_gene_unknown_src, "missing from open_targets_sources.tsv")

    # 5. Drug disease_links with non-open layer and restricted source
    def _drug_dl_bad_layer(doc: dict[str, Any]) -> None:
        d = next(item for item in doc["drugs"] if item["in_open_sources"] and item["disease_links"])
        d["disease_links"][0]["layer"] = "share_alike"

    _run_tampered_disease(_drug_dl_bad_layer, "non-open source row")

    def _drug_dl_restricted(doc: dict[str, Any]) -> None:
        d = next(item for item in doc["drugs"] if item["in_open_sources"] and item["disease_links"])
        d["disease_links"][0]["source"] = "chembl"
        d["disease_links"][0]["layer"] = "open_core"

    _run_tampered_disease(_drug_dl_restricted, "restricted/non-open source")

    # 6. Drug targets with non-open layer and unknown source
    def _drug_tgt_bad_layer(doc: dict[str, Any]) -> None:
        d = next(item for item in doc["drugs"] if item["in_open_sources"])
        d["targets"] = [
            {
                "gene_id": SYNTH_GENE_A,
                "symbol": "SYNTH_GENE_A",
                "action": "INHIBITOR",
                "action_label": "inhibitor",
                "associated_with_disease": True,
                "source": "impc",
                "source_name": "IMPC",
                "licence": "CC BY 4.0",
                "layer": "share_alike",
                "layer_label": "Share-alike",
            }
        ]

    _run_tampered_disease(_drug_tgt_bad_layer, "non-open source row")

    def _drug_tgt_unknown(doc: dict[str, Any]) -> None:
        d = next(item for item in doc["drugs"] if item["in_open_sources"])
        d["targets"] = [
            {
                "gene_id": SYNTH_GENE_A,
                "symbol": "SYNTH_GENE_A",
                "action": "INHIBITOR",
                "action_label": "inhibitor",
                "associated_with_disease": True,
                "source": "unlisted_drug_source",
                "source_name": "Unknown",
                "licence": "CC BY 4.0",
                "layer": "open_core",
                "layer_label": "Open",
            }
        ]

    _run_tampered_disease(_drug_tgt_unknown, "missing from open_targets_sources.tsv")

    # 7. Genes/drugs with in_open_sources=False must never enter open_targets_derived
    exp_skip = tmp_path / "exp_skip_closed"
    shutil.copytree(exp_open, exp_skip)
    doc_skip = copy.deepcopy(base_d)
    for g in doc_skip["genes"]:
        g["in_open_sources"] = False
    for d in doc_skip["drugs"]:
        d["in_open_sources"] = False
    (exp_skip / DISEASE_JSON).write_text(json.dumps(doc_skip), encoding="utf-8")
    rel_skip = tmp_path / "rel_skip"
    build_map_sqlite_release(exp_skip, rel_skip, reg=reg)
    conn = sqlite3.connect(rel_skip / MAP_SQLITE_FILENAME)
    try:
        assert conn.execute("SELECT COUNT(*) FROM open_targets_derived").fetchone()[0] == 0
    finally:
        conn.close()


def test_map_and_papers_pages_and_docs_link_sqlite_release(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_v03_entry(papers_root, "PMC0000984")
    assert validate_entry(e1, reg=reg) == []

    exp_dir = tmp_path / "export"
    rel_dir = tmp_path / "release"
    export_site_data(
        [DISEASE],
        papers_root,
        views,
        exp_dir,
        reg=reg,
        release_dir=rel_dir,
        github_repo="Harlan144/Agents4Bio",
    )

    site_dir = tmp_path / "dist"
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        site_url="https://agents4bio.com",
        github_repo="Harlan144/Agents4Bio",
        map_release_meta=rel_dir / MAP_RELEASE_META_FILENAME,
    )

    meta_doc = json.loads((rel_dir / MAP_RELEASE_META_FILENAME).read_text(encoding="utf-8"))
    expected_size = web_build._human_bytes(meta_doc["size_bytes"])
    expected_gz_size = web_build._human_bytes(meta_doc["gz_size_bytes"])

    for rel_page in ("map/index.html", "papers/index.html"):
        html_txt = (site_dir / rel_page).read_text(encoding="utf-8")
        assert "Download the full map" in html_txt
        assert "https://github.com/Harlan144/Agents4Bio/releases/download/map-latest/a4b_map.sqlite.gz" in html_txt
        assert "https://github.com/Harlan144/Agents4Bio/releases/download/map-latest/a4b_map.sqlite.gz.sha256" in html_txt
        assert "CC BY 4.0" in html_txt
        assert expected_size in html_txt
        assert expected_gz_size in html_txt
        expected_release_date = web_build._format_build_date_only(meta_doc["built_at"])
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", expected_release_date)
        download_card = html_txt.split('id="map-download"', 1)[1].split("</section>", 1)[0]
        assert f"built <strong>{expected_release_date}</strong>" in download_card
        assert meta_doc["built_at"] not in download_card
        assert "1 paper" in html_txt
        assert "gunzip -f a4b_map.sqlite.gz" in html_txt
        assert "sqlite3 a4b_map.sqlite" in html_txt

    readme_txt = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    join_md = (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")
    join_txt = (site_dir / "join.txt").read_text(encoding="utf-8")
    assert "releases/download/map-latest/a4b_map.sqlite.gz" in readme_txt
    assert "releases/download/map-latest/a4b_map.sqlite.gz.sha256" in readme_txt
    assert "gunzip -f a4b_map.sqlite.gz" in readme_txt
    assert "releases/download/map-latest/a4b_map.sqlite.gz" in join_md
    assert ".gz.sha256" in join_md
    assert join_txt == join_md

    # B3: HTML escaping & meta validation mutants in web/build.py
    export_obj = web_build.load_checked_export(exp_dir, REPO_ROOT)
    hostile_built_at_meta = {
        **meta_doc,
        "built_at": '2026-12-05T00:00:00Z<script>alert(1)</script>',
    }
    with pytest.raises(ValueError, match="unparseable built_at"):
        web_build._render_map_download_card(
            export_obj, "2026-12-05", map_release_meta=hostile_built_at_meta, github_repo="Harlan144/Agents4Bio"
        )

    hostile_meta = {
        **meta_doc,
        "download_url": 'https://example.org/a4b_map.sqlite?a="x"&b=<tag>',
        "sha256_url": 'https://example.org/a4b_map.sqlite.sha256?a="x"&b=<tag>',
        "built_at": "2026-12-05T00:00:00Z",
        "license": 'CC BY 4.0 "<img src=x><script>alert(1)</script>"',
    }
    card_html = web_build._render_map_download_card(
        export_obj, "2026-12-05", map_release_meta=hostile_meta, github_repo="Harlan144/Agents4Bio"
    )
    assert "<script>alert(1)</script>" not in card_html
    assert "<img src=x>" not in card_html
    assert "<tag>" not in card_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in card_html
    assert "&lt;img src=x&gt;" in card_html
    assert "&lt;tag&gt;" in card_html

    bad_url_meta = tmp_path / "bad_url_meta.json"
    bad_url_meta.write_text(json.dumps({**meta_doc, "download_url": "javascript:alert(1)"}), encoding="utf-8")
    with pytest.raises(ValueError, match="https://"):
        web_build._load_map_release_meta(bad_url_meta)

    bad_sha_meta = tmp_path / "bad_sha_meta.json"
    bad_sha_meta.write_text(json.dumps({**meta_doc, "sha256": "not-hex"}), encoding="utf-8")
    with pytest.raises(ValueError, match="64 lowercase hex"):
        web_build._load_map_release_meta(bad_sha_meta)

    with pytest.raises(FileNotFoundError):
        web_build.main(
            [
                "--export-dir",
                str(exp_dir),
                "--map-release-meta",
                str(tmp_path / "missing_meta.json"),
                "--out-dir",
                str(tmp_path / "out_missing_meta"),
            ]
        )


def test_pages_workflow_publish_map_release_security_invariants() -> None:
    raw = PAGES_YML.read_text(encoding="utf-8")
    wf = yaml.safe_load(raw)

    triggers = wf.get("on") or wf.get(True)
    assert set(triggers) == {"push", "workflow_dispatch", "schedule"}
    assert "pull_request" not in triggers
    assert "pull_request_target" not in raw
    assert wf["permissions"] == {}

    jobs = wf["jobs"]
    assert set(jobs) == {
        "build-wheelhouse",
        "build",
        "deploy",
        "publish-map-release",
        "pack-site-bundle",
        "publish-site-bundle",
    }
    assert jobs["build"]["timeout-minutes"] == 240
    assert jobs["pack-site-bundle"]["timeout-minutes"] == 45
    assert jobs["publish-map-release"]["timeout-minutes"] == 15
    assert jobs["publish-site-bundle"]["timeout-minutes"] == 15
    assert jobs["build"]["permissions"] == {"contents": "read", "pages": "read"}
    assert jobs["deploy"]["permissions"] == {"pages": "write", "id-token": "write"}
    # B2: deploy must wait for both build and publish-map-release
    assert jobs["deploy"]["needs"] == ["build", "publish-map-release"]

    map_art_steps = [
        s for s in jobs["build"]["steps"]
        if (s.get("with") or {}).get("name") == "map-sqlite-release"
    ]
    assert len(map_art_steps) == 1
    art_paths = map_art_steps[0]["with"]["path"]
    for rel_item in (
        "_site_work/release/a4b_map.sqlite",
        "_site_work/release/a4b_map.sqlite.sha256",
        "_site_work/release/a4b_map.sqlite.gz",
        "_site_work/release/a4b_map.sqlite.gz.sha256",
        "_site_work/release/LICENSE-DATA.md",
        "_site_work/release/map_release_meta.json",
    ):
        assert rel_item in art_paths

    pub = jobs["publish-map-release"]
    assert pub["permissions"] == {"contents": "write"}
    assert pub["needs"] == "build"
    assert pub["if"] == (
        "github.repository == 'Harlan144/Agents4Bio' "
        "&& github.ref == 'refs/heads/main' "
        "&& github.event_name != 'pull_request'"
    )

    sha_pin_re = re.compile(r"^actions/[A-Za-z0-9/_-]+@[0-9a-f]{40}$")
    for jname, job in jobs.items():
        for step in job["steps"]:
            if "uses" in step:
                uses = step["uses"]
                assert sha_pin_re.fullmatch(uses), f"{jname} unpinned action {uses!r}"
                if uses.startswith("actions/checkout@"):
                    assert (step.get("with") or {}).get("persist-credentials") is False
            if "run" in step:
                assert "${{" not in step["run"], f"{jname}: raw GitHub expression in run block"

    pub_steps = pub["steps"]
    assert any(s.get("uses", "").startswith("actions/checkout@") for s in pub_steps)
    assert any(s.get("uses", "").startswith("actions/download-artifact@") for s in pub_steps)
    pub_run = "\n".join(s.get("run", "") for s in pub_steps)
    assert "sha256sum -c a4b_map.sqlite.sha256" in pub_run
    assert "sha256sum -c a4b_map.sqlite.gz.sha256" in pub_run
    assert "gh release upload" in pub_run
    assert "--clobber" in pub_run
    assert "gh release create" in pub_run
    assert "gh release download" in pub_run
    assert "skipping release upload" in pub_run
    assert "_release_bundle/a4b_map.sqlite.gz" in pub_run
    assert "_release_bundle/a4b_map.sqlite.gz.sha256" in pub_run
    assert "_release_bundle/LICENSE-DATA.md" in pub_run

    # R3: .gz.sha256 is uploaded in its own separate gh release upload command *after* a4b_map.sqlite.gz
    upload_cmds: list[str] = []
    cur_cmd: list[str] = []
    for raw_ln in pub_run.splitlines():
        s = raw_ln.strip()
        if cur_cmd:
            cur_cmd.append(s)
            if not s.endswith("\\"):
                upload_cmds.append(" ".join(cur_cmd))
                cur_cmd = []
        elif s.startswith(("gh release upload", "gh release create")):
            cur_cmd = [s]
            if not s.endswith("\\"):
                upload_cmds.append(s)
                cur_cmd = []
    assert len(upload_cmds) == 4
    assert "_release_bundle/a4b_map.sqlite.gz " in upload_cmds[0]
    assert "_release_bundle/a4b_map.sqlite.gz.sha256" not in upload_cmds[0]
    assert "_release_bundle/a4b_map.sqlite.gz.sha256" in upload_cmds[1]
    assert "gh release create" in upload_cmds[2]
    assert "_release_bundle/a4b_map.sqlite.gz.sha256" not in upload_cmds[2]
    assert "gh release upload" in upload_cmds[3]
    assert "_release_bundle/a4b_map.sqlite.gz.sha256" in upload_cmds[3]

    # Execute the Python verification snippet inside publish-map-release against valid & tampered bundles
    m = re.search(r"python3 -I - <<'PYEOF'\n(.*?)\nPYEOF", pub_run, re.S)
    assert m is not None
    verify_code = m.group(1)
    with tempfile.TemporaryDirectory() as td:
        tmp_ws = Path(td)
        bundle = tmp_ws / "_release_bundle"
        bundle.mkdir()
        (tmp_ws / "LICENSE-DATA.md").write_text("open core CC BY 4.0\n", encoding="utf-8")
        (bundle / "LICENSE-DATA.md").write_text("open core CC BY 4.0\n", encoding="utf-8")
        db_bytes = b"SQLite format 3\x00test"
        db_sha = hashlib.sha256(db_bytes).hexdigest()
        gz_bytes = gzip.compress(db_bytes, compresslevel=6, mtime=0)
        gz_sha = hashlib.sha256(gz_bytes).hexdigest()
        (bundle / "a4b_map.sqlite").write_bytes(db_bytes)
        (bundle / "a4b_map.sqlite.sha256").write_text(f"{db_sha}  a4b_map.sqlite\n", encoding="utf-8")
        (bundle / "a4b_map.sqlite.gz").write_bytes(gz_bytes)
        (bundle / "a4b_map.sqlite.gz.sha256").write_text(f"{gz_sha}  a4b_map.sqlite.gz\n", encoding="utf-8")
        good_meta = {
            "paper_count": 1,
            "claim_count": 1,
            "node_count": 1,
            "link_count": 1,
            "build_commit": "447949f",
            "built_at": "2026-12-05T00:00:00Z",
            "size_bytes": len(db_bytes),
            "sha256": db_sha,
            "gz_size_bytes": len(gz_bytes),
            "gz_sha256": gz_sha,
            "license": DATA_LICENSE_NOTE,
        }
        (bundle / "map_release_meta.json").write_text(json.dumps(good_meta), encoding="utf-8")
        ok_proc = subprocess.run([sys.executable, "-I", "-c", verify_code], cwd=tmp_ws, capture_output=True, text=True)
        assert ok_proc.returncode == 0, ok_proc.stderr
        release_notes = (bundle / "release_notes.md").read_text(encoding="utf-8")
        assert f"{len(gz_bytes):,} bytes" in release_notes
        assert f"{len(db_bytes):,} bytes" in release_notes

        # Tampered meta sha256 / size_bytes / gz_sha256 / gz_size_bytes must fail
        for bad_patch in (
            {"sha256": "0" * 64},
            {"size_bytes": len(db_bytes) + 1},
            {"gz_sha256": "0" * 64},
            {"gz_size_bytes": len(gz_bytes) + 1},
        ):
            (bundle / "map_release_meta.json").write_text(
                json.dumps({**good_meta, **bad_patch}), encoding="utf-8"
            )
            bad_proc = subprocess.run([sys.executable, "-I", "-c", verify_code], cwd=tmp_ws, capture_output=True, text=True)
            assert bad_proc.returncode != 0, f"expected failure for {bad_patch}"

        # Tampered .gz payload (even with updated gz_sha256/gz_size_bytes) must fail decompression parity check
        tampered_gz = gzip.compress(b"SQLite format 3\x00evil", compresslevel=6, mtime=0)
        tampered_gz_sha = hashlib.sha256(tampered_gz).hexdigest()
        (bundle / "a4b_map.sqlite.gz").write_bytes(tampered_gz)
        (bundle / "a4b_map.sqlite.gz.sha256").write_text(
            f"{tampered_gz_sha}  a4b_map.sqlite.gz\n", encoding="utf-8"
        )
        (bundle / "map_release_meta.json").write_text(
            json.dumps({**good_meta, "gz_sha256": tampered_gz_sha, "gz_size_bytes": len(tampered_gz)}),
            encoding="utf-8",
        )
        bad_dec_proc = subprocess.run([sys.executable, "-I", "-c", verify_code], cwd=tmp_ws, capture_output=True, text=True)
        assert bad_dec_proc.returncode != 0
        assert "Decompressed" in bad_dec_proc.stderr

        # Restore .gz, tampered LICENSE-DATA.md must fail
        (bundle / "a4b_map.sqlite.gz").write_bytes(gz_bytes)
        (bundle / "a4b_map.sqlite.gz.sha256").write_text(f"{gz_sha}  a4b_map.sqlite.gz\n", encoding="utf-8")
        (bundle / "map_release_meta.json").write_text(json.dumps(good_meta), encoding="utf-8")
        (bundle / "LICENSE-DATA.md").write_text("tampered license\n", encoding="utf-8")
        bad_lic_proc = subprocess.run([sys.executable, "-I", "-c", verify_code], cwd=tmp_ws, capture_output=True, text=True)
        assert bad_lic_proc.returncode != 0


def test_map_sqlite_gz_deterministic_and_decompression_parity(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_v03_entry(papers_root, "PMC0000987")
    assert validate_entry(e1, reg=reg) == []

    exp_dir = tmp_path / "export"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)

    rel_a = tmp_path / "release_a"
    rel_b = tmp_path / "release_b"
    kw = dict(
        papers_root=papers_root,
        repo_root=REPO_ROOT,
        reg=reg,
        built_at="2026-12-20T00:00:00Z",
        build_commit="263cf81d",
        skip_git_history=True,
    )
    meta_a = build_map_sqlite_release(exp_dir, rel_a, **kw)
    meta_b = build_map_sqlite_release(exp_dir, rel_b, **kw)

    gz_a = (rel_a / MAP_SQLITE_GZ_FILENAME).read_bytes()
    gz_b = (rel_b / MAP_SQLITE_GZ_FILENAME).read_bytes()
    assert gz_a == gz_b
    assert (rel_a / MAP_SQLITE_GZ_SHA256_FILENAME).read_bytes() == (
        rel_b / MAP_SQLITE_GZ_SHA256_FILENAME
    ).read_bytes()
    assert gzip.decompress(gz_a) == (rel_a / MAP_SQLITE_FILENAME).read_bytes()
    assert meta_a["gz_sha256"] == meta_b["gz_sha256"]
    assert meta_a["gz_size_bytes"] == meta_b["gz_size_bytes"] == len(gz_a)


def test_ci_paper_gate_step3_runs_release_builder(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3 B1(a): ci_paper_gate.py Step 3 runs export_site_data(..., release_dir=...) and fails loudly on build error."""
    import a4b.compiler as compiler_mod
    import a4b.site as site_mod
    import ci_paper_gate as gate

    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / "scripts" / "check_path_leaks.py", repo / "scripts" / "check_path_leaks.py")
    shutil.copyfile(REPO_ROOT / "LICENSE-DATA.md", repo / "LICENSE-DATA.md")
    shutil.copytree(REPO_ROOT / "schema", repo / "schema")
    (repo / "imports" / "open_targets_open_core" / "MONDO_0001734").mkdir(parents=True)
    (repo / "imports" / "open_targets_open_core" / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")

    stage_src = _write_v03_entry(tmp_path / "staging_src", "PMC0001099", contributor="Jane Doe")
    raw_blobs = {name: (stage_src / name).read_bytes() for name in ("paper.yaml", "experiments.yaml", "claims.yaml")}
    cls = gate.FileClassification(
        kind="new",
        pmcid="PMC0001099",
        shard="PMC0001",
        folder="papers/PMC0001/PMC0001099",
        files_by_name={k: {"filename": f"papers/PMC0001/PMC0001099/{k}"} for k in gate.ENTRY_FILES},
    )

    real_run = subprocess.run

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd and cmd[0] == "git":
            return real_run(cmd, **kwargs)
        if "check-paper" in cmd:
            payload = {
                "result": "passed",
                "text_source": "fetched",
                "identity": "checked against the article's own identifiers",
                "licence": "checked against Europe PMC",
                "errors": [],
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if "check_path_leaks.py" in " ".join(cmd):
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"scanned_count": 3, "skipped_count": 0, "hits": []}), stderr=""
            )
        raise AssertionError(f"unexpected subprocess command: {cmd}")

    seen_release_dirs: list[Path | None] = []
    real_export = site_mod.export_site_data

    def wrapped_export(
        disease_ids: list[str],
        papers_root: str | Path,
        views_dir: str | Path,
        out_dir: str | Path,
        **kwargs: Any,
    ) -> dict[str, Any]:
        seen_release_dirs.append(kwargs.get("release_dir"))
        return real_export(
            [DISEASE],
            papers_root,
            views,
            out_dir,
            reg=kwargs.get("reg"),
            release_dir=kwargs.get("release_dir"),
            repo_root=kwargs.get("repo_root"),
        )

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls_, *a, **kw: reg))
    monkeypatch.setattr(compiler_mod, "materialize_open_core_views", lambda *a, **kw: {})
    monkeypatch.setattr(site_mod, "export_site_data", wrapped_export)
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1764936000")
    monkeypatch.setenv("GITHUB_SHA", "66fb017")

    out, errs = gate._stage_and_check_entry(repo, cls, raw_blobs)
    assert errs == []
    assert out is not None
    assert len(seen_release_dirs) == 1 and seen_release_dirs[0] is not None

    # If build_map_sqlite_release rejects the entry (e.g. runtime account token leak), Step 3 must fail
    acct_tok = "xtestacct99"
    bad_src = _write_v03_entry(
        tmp_path / "staging_bad",
        "PMC0001098",
        contributor="Jane Doe",
        title=f"Study by {acct_tok}",
    )
    bad_blobs = {name: (bad_src / name).read_bytes() for name in ("paper.yaml", "experiments.yaml", "claims.yaml")}
    bad_cls = gate.FileClassification(
        kind="new",
        pmcid="PMC0001098",
        shard="PMC0001",
        folder="papers/PMC0001/PMC0001098",
        files_by_name={k: {"filename": f"papers/PMC0001/PMC0001098/{k}"} for k in gate.ENTRY_FILES},
    )
    monkeypatch.setenv("USER", acct_tok)
    bad_out, bad_errs = gate._stage_and_check_entry(repo, bad_cls, bad_blobs)
    assert bad_out is None
    assert len(bad_errs) == 1
    assert "site export dry-run failed" in bad_errs[0]
    assert "local account/host" in bad_errs[0]
