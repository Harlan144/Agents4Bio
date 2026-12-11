"""KAN-264: quote-free Atom 1.0 feeds (static /feeds/all.xml, dynamic FastAPI routes, map_sqlite v0.2)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from typing import Any
import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(REPO_ROOT))

from a4b import feeds as a4b_feeds  # noqa: E402
from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.map_sqlite import MAP_SQLITE_FILENAME, MAP_SQLITE_SCHEMA_VERSION, build_map_sqlite_release  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.server import create_app  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    SYNTH_DISEASE,
    SYNTH_DISEASE_ALT,
    SYNTH_GENE_A,
    SYNTH_GENE_B,
    SYNTH_GENE_C,
    patch_registry_load,
    with_synth_ot_registry,
)
import web.build as web_build  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
ATOM_NS = "http://www.w3.org/2005/Atom"
ATOM_TAG = f"{{{ATOM_NS}}}"
HUMAN = "NCBITaxon:9606"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_connect = socket.socket.connect

    def guarded_connect(self: socket.socket, address: Any) -> Any:
        host = address[0] if isinstance(address, tuple) and address else None
        if host in {"127.0.0.1", "::1", "localhost"}:
            return orig_connect(self, address)
        raise RuntimeError(f"tests must not touch external network: {address!r}")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    patch_registry_load(monkeypatch)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def views(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("kan264_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=["open_core", "share_alike"])
    return out / "views"


def _write_paper_entry(
    papers_root: Path,
    paper_id: str,
    *,
    subject_id: str = SYNTH_GENE_A,
    subject_label: str = "SYNTH_GENE_A",
    object_id: str = SYNTH_DISEASE,
    object_label: str = "synthetic fixture condition A",
    object_kind: str = "disease",
    predicate: str = "differs_between",
    direction: str = "increase",
    design: str = "controlled_laboratory_experiment",
    section: str = "Results",
    figure_or_table: str | None = "Figure 2B",
    quote: str | None = None,
    short_anchor: str | None = None,
    sentence_sha256: str | None = None,
    title: str | None = None,
    year: int = 2025,
    retracted: bool = False,
    access_status: str = "open_access_reuse",
    licence: str = "CC-BY-4.0",
    dataset_accession: str | None = None,
    context_disease: list[dict[str, Any]] | None = None,
) -> Path:
    dest = papers_root / paper_id[:7] / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.4", "paper_id": paper_id}
    paper_doc: dict[str, Any] = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmid": "99990001",
        "pmcid": paper_id,
        "doi": f"10.1234/fake.{paper_id.lower()}",
        "title": title or f"Study on {subject_label} in {paper_id}",
        "year": year,
        "journal": "Journal of Synthetic Tests",
        "access_status": access_status,
        "license": licence,
        "retracted": retracted,
        "provenance": {
            "contributor": "test_contrib",
            "agent": "test-agent",
            "model": "test-model",
        },
    }
    ctx_obj: dict[str, Any] = {
        "context_id": "ctx1",
        "taxon": HUMAN,
        "anatomy": [{"kind": "anatomy", "label": "kidney", "id": "UBERON:0002113"}],
        "cell_type": [],
        "model_system": "human_in_vivo",
        "sex": "not_reported",
        "age_or_stage": "not_reported",
    }
    if context_disease is not None:
        ctx_obj["disease_state"] = context_disease[0] if isinstance(context_disease, list) else context_disease

    data_avail: dict[str, Any] = {"kind": "not_deposited", "accession_or_file": None}
    datasets_list: list[dict[str, Any]] = []
    if dataset_accession:
        data_avail = {"kind": "deposited_accession", "accession_or_file": dataset_accession}
        datasets_list = [
            {
                "dataset_id": dataset_accession,
                "repository": "GEO",
                "use": "deposited",
                "described_as": f"GEO {dataset_accession}",
                "source_kind": "repository",
                "locatable": True,
            }
        ]

    exp_obj: dict[str, Any] = {
        "experiment_id": "exp1",
        "locator": figure_or_table or "Results",
        "assay": "UNRESOLVED:FAKE_ASSAY",
        "design": design,
        "context_id": "ctx1",
        "reported_n": "not_reported",
        "reported_unit": "not_reported",
        "data_availability": data_avail,
    }
    if datasets_list:
        exp_obj["datasets"] = datasets_list

    locator: dict[str, Any] = {"section": section}
    if figure_or_table is not None:
        locator["figure_or_table"] = figure_or_table
    if access_status == "free_to_read_no_reuse":
        locator["sentence_sha256"] = sentence_sha256 or ("a" * 64)
        locator["short_anchor"] = short_anchor or f"ANCHOR_TEXT_{paper_id}"
    else:
        locator["quote"] = quote or f"Verbatim quote from {paper_id}."

    claims = [
        {
            "claim_id": "c01",
            "subject": {"kind": "rna", "label": subject_label, "id": subject_id},
            "predicate": predicate,
            "object": {"kind": object_kind, "label": object_label, "id": object_id},
            "direction": direction,
            "comparison": {"type": "two_group", "comparator": {"label": "control"}},
            "context_id": "ctx1",
            "significance": "significant",
            "claim_type": "qualitative_result",
            "asserted_strength": "associational",
            "author_certainty": "demonstrated",
            "backed_by": ["exp1"],
            "rests_on": "text",
            "locator": locator,
        }
    ]
    (dest / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (dest / "experiments.yaml").write_text(
        yaml.safe_dump({**head, "models": [], "contexts": [ctx_obj], "experiments": [exp_obj]}, sort_keys=False),
        encoding="utf-8",
    )
    (dest / "claims.yaml").write_text(
        yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False),
        encoding="utf-8",
    )
    return dest


def _parse_atom(xml_bytes: bytes) -> ET.Element:
    root = ET.fromstring(xml_bytes.decode("utf-8"))
    assert root.tag == f"{ATOM_TAG}feed"
    return root


def test_map_sqlite_v02_columns_git_timestamps_and_no_quotes(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    repo = tmp_path / "git_repo"
    papers_root = repo / "papers"
    papers_root.mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "user@example.org"], cwd=repo, check=True)

    quote_sentinel = "SENTINEL_VERBATIM_QUOTE_NEVER_IN_SQLITE_9911"
    anchor_sentinel = "SENTINEL_SHORT_ANCHOR_NEVER_IN_SQLITE_9922"
    sha_sentinel = "f" * 64

    e1 = _write_paper_entry(
        papers_root,
        "PMC0001201",
        design="prospective_cohort",
        section="Results",
        figure_or_table="Figure 3A",
        quote=quote_sentinel,
        year=2018,
    )
    e2 = _write_paper_entry(
        papers_root,
        "PMC0001202",
        subject_id=SYNTH_GENE_B,
        subject_label="SYNTH_GENE_B",
        design="case_control",
        section="Discussion",
        figure_or_table="Table 1",
        access_status="free_to_read_no_reuse",
        licence="publisher_no_reuse",
        short_anchor=anchor_sentinel,
        sentence_sha256=sha_sentinel,
        year=2024,
    )
    for ed in (e1, e2):
        assert validate_entry(ed, reg=reg) == []

    # Commit PMC0001201 with an explicit deterministic timestamp newer than PMC0001202's year
    subprocess.run(["git", "add", "papers/PMC0001/PMC0001201"], cwd=repo, check=True)
    env_c1 = {
        **os.environ,
        "GIT_AUTHOR_DATE": "2026-11-15T08:30:00Z",
        "GIT_COMMITTER_DATE": "2026-11-15T08:30:00Z",
    }
    subprocess.run(["git", "commit", "-m", "Add PMC0001201"], cwd=repo, env=env_c1, check=True, capture_output=True)

    exp_dir = tmp_path / "export"
    rel_dir = tmp_path / "release"
    export_site_data(
        [SYNTH_DISEASE],
        papers_root,
        views,
        exp_dir,
        reg=reg,
        release_dir=rel_dir,
        repo_root=REPO_ROOT,
    )

    db_path = rel_dir / MAP_SQLITE_FILENAME
    raw_db_bytes = db_path.read_bytes()
    assert quote_sentinel.encode("utf-8") not in raw_db_bytes
    assert anchor_sentinel.encode("utf-8") not in raw_db_bytes
    assert sha_sentinel.encode("utf-8") not in raw_db_bytes

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        assert MAP_SQLITE_SCHEMA_VERSION == "0.3"
        sv = conn.execute("SELECT schema_version FROM meta").fetchone()[0]
        assert sv == "0.3"

        claim_cols = {str(r[1]).lower() for r in conn.execute("PRAGMA table_info(claims)")}
        assert {"locator_section", "locator_figure_or_table", "study_design"} <= claim_cols
        assert not (claim_cols & {"quote", "short_anchor", "sentence_sha256"})

        # PMC0001201 got git first-commit timestamp; uncommitted PMC0001202 fell back to <year>-01-01T00:00:00Z
        p1_added = conn.execute("SELECT added_at FROM papers WHERE paper_id = 'PMC0001201'").fetchone()[0]
        p2_added = conn.execute("SELECT added_at FROM papers WHERE paper_id = 'PMC0001202'").fetchone()[0]
        assert p1_added == "2026-11-15T08:30:00Z"
        assert p2_added == "2024-01-01T00:00:00Z"

        c1_meta = conn.execute(
            "SELECT locator_section, locator_figure_or_table, study_design FROM claims WHERE paper_id = 'PMC0001201'"
        ).fetchone()
        assert c1_meta == ("Results", "Figure 3A", "prospective_cohort")

        # Fallback path without v02_entries (reading directly from papers_root) matches identically
        rel_no_v02 = tmp_path / "release_no_v02"
        build_map_sqlite_release(exp_dir, rel_no_v02, papers_root=papers_root, repo_root=REPO_ROOT, reg=reg)
        with sqlite3.connect(f"file:{rel_no_v02 / MAP_SQLITE_FILENAME}?mode=ro", uri=True) as conn2:
            assert conn2.execute(
                "SELECT locator_section, locator_figure_or_table, study_design FROM claims WHERE paper_id = 'PMC0001201'"
            ).fetchone() == ("Results", "Figure 3A", "prospective_cohort")
            assert conn2.execute("SELECT added_at FROM papers WHERE paper_id = 'PMC0001201'").fetchone()[0] == "2026-11-15T08:30:00Z"

        # claim_diseases index table exists and is used by EXPLAIN QUERY PLAN
        cd_rows = conn.execute("SELECT claim_id, disease_id FROM claim_diseases ORDER BY claim_id").fetchall()
        assert ("PMC0001201.c01", SYNTH_DISEASE) in cd_rows
        eqp = " ".join(
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT claim_id FROM claim_diseases WHERE disease_id = ?",
                (SYNTH_DISEASE,),
            )
        )
        assert "USING COVERING INDEX idx_claim_diseases_disease" in eqp or "USING INDEX idx_claim_diseases_disease" in eqp
        assert "SCAN claim_diseases" not in eqp
    finally:
        conn.close()


def test_static_all_feed_determinism_granularity_autodiscovery_and_no_quotes(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    quote_sentinel = "STATIC_FEED_QUOTE_SENTINEL_DO_NOT_LEAK_7741"
    anchor_sentinel = "STATIC_FEED_ANCHOR_SENTINEL_DO_NOT_LEAK_7742"

    # Two independent papers backing the same link -> forms 1 multi-paper 'edge'
    e1 = _write_paper_entry(
        papers_root,
        "PMC0001301",
        subject_id=SYNTH_GENE_A,
        subject_label="SYNTH_GENE_A",
        dataset_accession="GSE100001",
        quote=quote_sentinel,
        year=2024,
    )
    e2 = _write_paper_entry(
        papers_root,
        "PMC0001302",
        subject_id=SYNTH_GENE_A,
        subject_label="SYNTH_GENE_A",
        dataset_accession="GSE100002",
        access_status="free_to_read_no_reuse",
        licence="publisher_no_reuse",
        short_anchor=anchor_sentinel,
        year=2025,
    )
    # Single-paper claim on a different gene -> emits paper entry only, NOT a multi-paper edge entry
    e3 = _write_paper_entry(
        papers_root,
        "PMC0001303",
        subject_id=SYNTH_GENE_B,
        subject_label="SYNTH_GENE_B",
        year=2023,
    )
    for ed in (e1, e2, e3):
        assert validate_entry(ed, reg=reg) == []

    exp_dir = tmp_path / "export"
    export_site_data([SYNTH_DISEASE], papers_root, views, exp_dir, reg=reg, repo_root=REPO_ROOT)

    site_1 = tmp_path / "dist_1"
    site_2 = tmp_path / "dist_2"
    web_build.build_first_slice(
        exp_dir,
        site_1,
        repo_root=REPO_ROOT,
        built_at="2026-12-08 12:00 UTC",
        site_url="https://agents4bio.com",
        papers_root=papers_root,
    )
    time.sleep(1.1)
    web_build.build_first_slice(
        exp_dir,
        site_2,
        repo_root=REPO_ROOT,
        built_at="2026-12-08 12:00 UTC",
        site_url="https://agents4bio.com",
        papers_root=papers_root,
    )

    feed_1 = site_1 / "feeds" / "all.xml"
    feed_2 = site_2 / "feeds" / "all.xml"
    assert feed_1.is_file()
    # Owner choice 1: only all.xml in static site feeds/
    assert sorted(p.relative_to(site_1 / "feeds").as_posix() for p in (site_1 / "feeds").rglob("*")) == ["all.xml"]
    # Determinism across repeated runs
    feed_bytes = feed_1.read_bytes()
    assert feed_bytes == feed_2.read_bytes()

    feed_txt = feed_bytes.decode("utf-8")
    assert quote_sentinel not in feed_txt
    assert anchor_sentinel not in feed_txt

    # Owner choice 2: 3 paper entries + 1 multi-paper edge entry = 4 entries
    root = _parse_atom(feed_bytes)
    entries = root.findall(f"{ATOM_TAG}entry")
    assert len(entries) == 4
    entry_ids = [ent.findtext(f"{ATOM_TAG}id") for ent in entries]
    paper_entries = [eid for eid in entry_ids if eid and ":paper/" in eid]
    edge_entries = [eid for eid in entry_ids if eid and ":edge/" in eid]
    assert sorted(paper_entries) == [
        "tag:agents4bio.com,2026:paper/PMC0001301",
        "tag:agents4bio.com,2026:paper/PMC0001302",
        "tag:agents4bio.com,2026:paper/PMC0001303",
    ]
    assert len(edge_entries) == 1

    # Ordered newest-first
    updated_list = [ent.findtext(f"{ATOM_TAG}updated") or "" for ent in entries]
    assert updated_list == sorted(updated_list, reverse=True)

    # Check autodiscovery <link rel="alternate"> and footer link, and exclusion from sitemap.xml
    for rel in ("index.html", "live/index.html", "papers/index.html", "desk/index.html", "paper/index.html"):
        html_txt = (site_1 / rel).read_text(encoding="utf-8")
        assert 'type="application/atom+xml"' in html_txt
        assert "feeds/all.xml" in html_txt
        assert "/feeds/entity/" not in html_txt
        assert "/feeds/paper/" not in html_txt
        footer_m = re.search(r"<footer[\s\S]*?</footer>", html_txt)
        assert footer_m is not None
        assert "feeds/all.xml" in footer_m.group(0)
        assert "Atom feed" in footer_m.group(0)

    # Pin <summary type="text"> (never html)
    for ent in entries:
        sum_el = ent.find(f"{ATOM_TAG}summary")
        assert sum_el is not None and sum_el.attrib.get("type") == "text"

    sitemap_txt = (site_1 / "sitemap.xml").read_text(encoding="utf-8")
    assert "feeds/all.xml" not in sitemap_txt

    # Single-file specimens omit <link rel="alternate" type="application/atom+xml">
    spec_dir = tmp_path / "specimens"
    web_build.build_single_file_specimens(exp_dir, spec_dir, repo_root=REPO_ROOT, built_at="2026-12-08 12:00 UTC")
    for spec_name in ("home.html", "walkthrough.html", "claims_map.html"):
        spec_txt = (spec_dir / spec_name).read_text(encoding="utf-8")
        assert 'type="application/atom+xml"' not in spec_txt


def test_dynamic_feed_routes_caching_security_and_edge_cases(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    quote_sentinel = "DYNAMIC_FEED_QUOTE_SENTINEL_DO_NOT_LEAK_5531"
    anchor_sentinel = "DYNAMIC_FEED_ANCHOR_SENTINEL_DO_NOT_LEAK_5532"
    hostile_title = 'Hostile & "quotes" \'single\' \x07\x0b ]]> <unclosed Title'

    # Watched paper PMC0001401: gene A -> disease A (increase)
    e1 = _write_paper_entry(
        papers_root,
        "PMC0001401",
        subject_id=SYNTH_GENE_A,
        subject_label="SYNTH_GENE_A",
        direction="increase",
        dataset_accession="GSE200001",
        quote=quote_sentinel,
        year=2024,
    )
    # Corroborating paper PMC0001402: same link (gene A -> disease A, increase)
    e2 = _write_paper_entry(
        papers_root,
        "PMC0001402",
        subject_id=SYNTH_GENE_A,
        subject_label="SYNTH_GENE_A",
        direction="increase",
        dataset_accession="GSE200002",
        title=hostile_title,
        year=2025,
    )
    # Conflicting paper PMC0001403: same link (gene A -> disease A, decrease)
    e3 = _write_paper_entry(
        papers_root,
        "PMC0001403",
        subject_id=SYNTH_GENE_A,
        subject_label="SYNTH_GENE_A",
        direction="decrease",
        dataset_accession="GSE200003",
        access_status="free_to_read_no_reuse",
        licence="publisher_no_reuse",
        short_anchor=anchor_sentinel,
        year=2026,
    )
    # Related entity paper PMC0001404: gene A -> gene B (shared canonical entity gene A)
    e4 = _write_paper_entry(
        papers_root,
        "PMC0001404",
        subject_id=SYNTH_GENE_A,
        subject_label="SYNTH_GENE_A",
        object_id=SYNTH_GENE_B,
        object_label="SYNTH_GENE_B",
        object_kind="rna",
        predicate="increases",
        direction="increase",
        year=2025,
    )
    # Isolated retracted paper PMC0001405 on gene C (no cross-paper entity overlap)
    e5 = _write_paper_entry(
        papers_root,
        "PMC0001405",
        subject_id=SYNTH_GENE_C,
        subject_label="SYNTH_GENE_C",
        object_id="UBERON:0002107",
        object_label="liver",
        object_kind="anatomy",
        predicate="increases",
        direction="increase",
        retracted=True,
        year=2022,
    )
    for ed in (e1, e2, e3, e4, e5):
        assert validate_entry(ed, reg=reg) == []

    exp_dir = tmp_path / "export"
    rel_dir = tmp_path / "release"
    export_site_data(
        [SYNTH_DISEASE],
        papers_root,
        views,
        exp_dir,
        reg=reg,
        release_dir=rel_dir,
        repo_root=REPO_ROOT,
    )

    site_dir = tmp_path / "site_out"
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-08 12:00 UTC",
        site_url="https://agents4bio.com",
        papers_root=papers_root,
    )

    import shutil

    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    shutil.copytree(site_dir, bundle_dir / "site")
    shutil.copytree(rel_dir, bundle_dir / "map")

    app = create_app(bundle_dir)
    client = TestClient(app)

    # 1. /feeds/all.xml static serving + headers + ETag + 304 + HEAD
    r_all = client.get("/feeds/all.xml")
    assert r_all.status_code == 200
    assert r_all.headers["content-type"] == "application/atom+xml; charset=utf-8"
    assert r_all.headers["cache-control"] == "public, max-age=300"
    assert r_all.headers["x-content-type-options"] == "nosniff"
    etag_all = r_all.headers["etag"]
    assert etag_all.startswith('"a4b-')
    _parse_atom(r_all.content)

    r_all_head = client.head("/feeds/all.xml")
    assert r_all_head.status_code == 200
    assert r_all_head.headers["content-type"] == "application/atom+xml; charset=utf-8"
    assert int(r_all_head.headers["content-length"]) == len(r_all.content)
    assert r_all_head.content == b""

    r_all_304 = client.get("/feeds/all.xml", headers={"If-None-Match": etag_all})
    assert r_all_304.status_code == 304
    assert r_all_304.headers["etag"] == etag_all
    assert r_all_304.content == b""

    # Weak, comma-separated list, and wildcard If-None-Match forms on existing feeds
    assert client.get("/feeds/all.xml", headers={"If-None-Match": f"W/{etag_all}"}).status_code == 304
    assert client.get("/feeds/all.xml", headers={"If-None-Match": f'"deadbeef", {etag_all}'}).status_code == 304
    assert client.get("/feeds/all.xml", headers={"If-None-Match": "*"}).status_code == 304

    # 2. /feeds/entity/{curie}.xml (literal colon + %3A, XML injection escaped, zero quotes)
    r_ent = client.get(f"/feeds/entity/{SYNTH_GENE_A}.xml")
    assert r_ent.status_code == 200
    assert r_ent.headers["content-type"] == "application/atom+xml; charset=utf-8"
    ent_root = _parse_atom(r_ent.content)
    ent_entries = ent_root.findall(f"{ATOM_TAG}entry")
    assert len(ent_entries) == 4
    ent_txt = r_ent.content.decode("utf-8")
    assert quote_sentinel not in ent_txt
    assert anchor_sentinel not in ent_txt
    assert "<script>alert(1)</script>" not in ent_txt
    assert "]]>" not in ent_txt
    assert "&amp;" in ent_txt
    assert "&lt;unclosed" in ent_txt
    assert "]]&gt;" in ent_txt
    assert "\x07" not in ent_txt and "\x0b" not in ent_txt

    # Also test direct SQLite hostile <script> injection resistance in feeds.py
    injected_db = tmp_path / "injected.sqlite"
    shutil.copyfile(bundle_dir / "map" / MAP_SQLITE_FILENAME, injected_db)
    with sqlite3.connect(injected_db) as iconn:
        iconn.execute(
            "UPDATE papers SET title = ? WHERE paper_id = 'PMC0001402'",
            ('<script>alert(1)</script> & "q" \x00\x07 ]]>',),
        )
        iconn.commit()
    inj_xml = a4b_feeds.build_entity_feed_xml(injected_db, SYNTH_GENE_A).decode("utf-8")
    _parse_atom(inj_xml.encode("utf-8"))
    assert "<script>alert(1)</script>" not in inj_xml
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in inj_xml
    assert "]]>" not in inj_xml
    assert "\x00" not in inj_xml and "\x07" not in inj_xml

    # 304 short-circuits BEFORE querying SQLite
    with monkeypatch.context() as mp:
        def boom(*_a: Any, **_kw: Any) -> bytes:
            raise AssertionError("SQLite should not be queried on matching If-None-Match")

        mp.setattr("a4b.server.build_entity_feed_xml", boom)
        r_ent_304 = client.get(
            f"/feeds/entity/{SYNTH_GENE_A}.xml",
            headers={"If-None-Match": r_ent.headers["etag"]},
        )
        assert r_ent_304.status_code == 304
        assert r_ent_304.content == b""

    # 3. /feeds/disease/{mondo_id}.xml (literal : and %3A identical, canonical /disease/?id= link, empty 200 for OT-only disease)
    r_dis_lit = client.get(f"/feeds/disease/{SYNTH_DISEASE}.xml")
    r_dis_enc = client.get(f"/feeds/disease/{SYNTH_DISEASE.replace(':', '%3A')}.xml")
    assert r_dis_lit.status_code == 200
    assert r_dis_enc.status_code == 200
    assert r_dis_lit.content == r_dis_enc.content
    assert r_dis_lit.headers["etag"] == r_dis_enc.headers["etag"]
    dis_root = _parse_atom(r_dis_lit.content)
    self_href = next(
        el.attrib["href"]
        for el in dis_root.findall(f"{ATOM_TAG}link")
        if el.attrib.get("rel") == "self"
    )
    alt_href = next(
        el.attrib["href"]
        for el in dis_root.findall(f"{ATOM_TAG}link")
        if el.attrib.get("rel") == "alternate"
    )
    assert self_href == f"https://agents4bio.com/feeds/disease/{SYNTH_DISEASE}.xml"
    assert alt_href == f"https://agents4bio.com/disease/?id=MONDO%3A9999001"
    assert len(dis_root.findall(f"{ATOM_TAG}entry")) == 3  # e1, e2, e3 (not e4, not e5)

    # Known disease in open_targets_derived with 0 paper claims -> 200 OK with 0 entries
    papers_iso = tmp_path / "papers_iso"
    papers_iso.mkdir()
    shutil.copytree(e5, papers_iso / "PMC0001405")
    exp_iso = tmp_path / "export_iso"
    rel_iso = tmp_path / "release_iso"
    export_site_data([SYNTH_DISEASE], papers_iso, views, exp_iso, reg=reg, release_dir=rel_iso, repo_root=REPO_ROOT)
    bundle_iso = tmp_path / "bundle_iso"
    bundle_iso.mkdir()
    shutil.copytree(site_dir, bundle_iso / "site")
    shutil.copytree(rel_iso, bundle_iso / "map")
    iso_client = TestClient(create_app(bundle_iso))
    r_dis_empty = iso_client.get(f"/feeds/disease/{SYNTH_DISEASE}.xml")
    assert r_dis_empty.status_code == 200
    assert r_dis_empty.headers["content-type"] == "application/atom+xml; charset=utf-8"
    assert _parse_atom(r_dis_empty.content).findall(f"{ATOM_TAG}entry") == []

    # 4. /feeds/paper/{pmcid}.xml (watched paper: corroborates, conflicts, related_claim, retracted notice)
    r_pap = client.get("/feeds/paper/PMC0001401.xml")
    assert r_pap.status_code == 200
    pap_root = _parse_atom(r_pap.content)
    pap_entries = pap_root.findall(f"{ATOM_TAG}entry")
    assert len(pap_entries) == 3  # PMC0001402 (corroborates), PMC0001403 (conflicts), PMC0001404 (related)
    cats_by_title = {
        (ent.findtext(f"{ATOM_TAG}title") or ""): {c.attrib["term"] for c in ent.findall(f"{ATOM_TAG}category")}
        for ent in pap_entries
    }
    assert any("watch:corroborates" in cs and t.startswith("[Corroborates]") for t, cs in cats_by_title.items())
    assert any("watch:conflicts" in cs and t.startswith("[Conflict]") for t, cs in cats_by_title.items())
    assert any("watch:related_claim" in cs and t.startswith("[Related claim]") for t, cs in cats_by_title.items())

    # Watched retracted paper with 0 cross-paper links emits retraction status notice
    r_ret = client.get("/feeds/paper/PMC0001405.xml")
    assert r_ret.status_code == 200
    ret_entries = _parse_atom(r_ret.content).findall(f"{ATOM_TAG}entry")
    assert len(ret_entries) == 1
    assert (ret_entries[0].findtext(f"{ATOM_TAG}title") or "").startswith("[Retracted]")

    # Watched non-retracted paper with 0 cross-paper links -> 200 OK with 0 entries
    # (Add a paper with an unresolved node so it has 0 cross-paper links)
    r_pap_none = client.get("/feeds/paper/PMC0001404.xml")
    assert r_pap_none.status_code == 200
    # PMC0001404 shares SYNTH_GENE_A with 1401/1402/1403, so those appear as related_claim
    assert len(_parse_atom(r_pap_none.content).findall(f"{ATOM_TAG}entry")) == 3

    # 5. 400 invalid IDs (never 500 or redirect)
    for bad_path in (
        "/feeds/entity/UNRESOLVED:TP53.xml",
        "/feeds/entity/PENDING:123.xml",
        "/feeds/entity/foo:bar.xml",
        "/feeds/entity/MONDO:123.xml",
        "/feeds/entity/gene:TP53.xml",
        "/feeds/entity/A..B.xml",
        "/feeds/entity/bad%20curie.xml",
        "/feeds/entity/bad;id.xml",
        "/feeds/entity/bad'id.xml",
        f"/feeds/entity/{'A' * 65}.xml",
        "/feeds/entity/..%2fetc%2fpasswd.xml",
        "/feeds/entity/bad%00id.xml",
        "/feeds/paper/PMC_DEMO_1.xml",
        "/feeds/paper/PMC1234extra.xml",
        "/feeds/paper/notapmc.xml",
        "/feeds/disease/MONDO_9999001.xml",
        "/feeds/disease/MONDO:123.xml",
        "/feeds/disease/MONDO:1234567extra.xml",
        "/feeds/disease/DOID:1234567.xml",
    ):
        r_bad = client.get(bad_path, follow_redirects=False)
        assert r_bad.status_code in {400, 403, 404}, f"{bad_path} -> {r_bad.status_code}"
        assert "location" not in r_bad.headers
        if r_bad.status_code == 400:
            assert r_bad.headers["cache-control"] == "no-store"

    for explicit_400 in (
        "/feeds/entity/UNRESOLVED:TP53.xml",
        "/feeds/entity/PENDING:123.xml",
        "/feeds/entity/foo:bar.xml",
        "/feeds/entity/MONDO:123.xml",
        "/feeds/entity/gene:TP53.xml",
        "/feeds/entity/A..B.xml",
        "/feeds/paper/PMC_DEMO_1.xml",
        "/feeds/paper/PMC1234extra.xml",
        "/feeds/paper/notapmc.xml",
        "/feeds/disease/MONDO_9999001.xml",
        "/feeds/disease/MONDO:123.xml",
        "/feeds/disease/MONDO:1234567extra.xml",
    ):
        r400 = client.get(explicit_400)
        assert r400.status_code == 400
        assert r400.json() == {"error": "invalid feed identifier"}
        assert r400.headers["cache-control"] == "no-store"

    # 6. 404 unknown valid-format IDs + demo PMC0000001
    for missing_path in (
        "/feeds/entity/HGNC:9999999.xml",
        "/feeds/paper/PMC9999999.xml",
        "/feeds/paper/PMC0000001.xml",
        "/feeds/disease/MONDO:1234567.xml",
    ):
        r404 = client.get(missing_path)
        assert r404.status_code == 404
        assert r404.json() == {"error": "feed target not found"}
        assert r404.headers["cache-control"] == "no-store"

    # 7. 405 Method Not Allowed
    for feed_url in (
        "/feeds/all.xml",
        f"/feeds/entity/{SYNTH_GENE_A}.xml",
        "/feeds/paper/PMC0001401.xml",
        f"/feeds/disease/{SYNTH_DISEASE}.xml",
    ):
        r405 = client.post(feed_url)
        assert r405.status_code == 405
        assert r405.headers.get("allow") == "GET, HEAD"

    # 8. 503 Service Unavailable on SQLite progress-handler timeout
    with monkeypatch.context() as mp:
        mp.setattr(a4b_feeds, "SQLITE_TIMEOUT_MS", 0)
        # Re-bind default timeout check via wrapper or default arg
        orig_entity = a4b_feeds.build_entity_feed_xml
        mp.setattr(
            "a4b.server.build_entity_feed_xml",
            lambda db, curie, **kw: orig_entity(db, curie, timeout_ms=0, **kw),
        )
        r503 = client.get(f"/feeds/entity/{SYNTH_GENE_A}.xml")
        assert r503.status_code == 503
        assert r503.headers["retry-after"] == "5"
        assert r503.headers["cache-control"] == "no-store"

    # 9. Dynamic /feeds/all.xml fallback when static site/feeds/all.xml is absent
    (bundle_dir / "site" / "feeds" / "all.xml").unlink()
    r_all_dyn = client.get("/feeds/all.xml")
    assert r_all_dyn.status_code == 200
    assert r_all_dyn.headers["content-type"] == "application/atom+xml; charset=utf-8"
    dyn_root = _parse_atom(r_all_dyn.content)
    assert len(dyn_root.findall(f"{ATOM_TAG}entry")) >= 5


def test_feed_entry_cap_50_and_empty_watched_paper(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    # Build 55 papers touching SYNTH_GENE_A so entity feed has > 50 claims and must cap at 50
    for idx in range(55):
        pid = f"PMC0002{idx:03d}"
        ed = _write_paper_entry(
            papers_root,
            pid,
            subject_id=SYNTH_GENE_A,
            subject_label="SYNTH_GENE_A",
            year=1970 + idx,
        )
        assert validate_entry(ed, reg=reg) == []

    # Add an isolated non-retracted paper with no shared canonical entities (object is UNRESOLVED)
    iso_dir = papers_root / "PMC0003" / "PMC0003001"
    iso_dir.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.4", "paper_id": "PMC0003001"}
    (iso_dir / "paper.yaml").write_text(
        yaml.safe_dump(
            {
                **head,
                "registry_version": "2026.12.ensembl-verified-v0.2",
                "kind": "research",
                "pmid": "99993001",
                "pmcid": "PMC0003001",
                "doi": "10.1234/fake.pmc0003001",
                "title": "Isolated paper with no cross-paper links",
                "year": 2026,
                "journal": "Journal of Synthetic Tests",
                "access_status": "open_access_reuse",
                "license": "CC-BY-4.0",
                "retracted": False,
                "provenance": {"contributor": "test_contrib", "agent": "a", "model": "m"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (iso_dir / "experiments.yaml").write_text(
        yaml.safe_dump(
            {
                **head,
                "models": [],
                "contexts": [
                    {
                        "context_id": "ctx1",
                        "taxon": HUMAN,
                        "anatomy": [],
                        "cell_type": [],
                        "model_system": "human_in_vivo",
                        "sex": "not_reported",
                        "age_or_stage": "not_reported",
                    }
                ],
                "experiments": [
                    {
                        "experiment_id": "exp1",
                        "locator": "Fig 1",
                        "assay": "UNRESOLVED:FAKE",
                        "design": "cross_sectional",
                        "context_id": "ctx1",
                        "reported_n": "not_reported",
                        "reported_unit": "not_reported",
                        "data_availability": {"kind": "not_deposited", "accession_or_file": None},
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (iso_dir / "claims.yaml").write_text(
        yaml.safe_dump(
            {
                **head,
                "claims": [
                    {
                        "claim_id": "c01",
                        "subject": {"kind": "pathway_or_process", "label": "unique synthetic pathway xyz"},
                        "predicate": "increases",
                        "object": {"kind": "measured_outcome", "label": "unique synthetic score xyz"},
                        "direction": "increase",
                        "comparison": {"type": "two_group", "comparator": {"label": "control"}},
                        "context_id": "ctx1",
                        "significance": "significant",
                        "claim_type": "qualitative_result",
                        "asserted_strength": "associational",
                        "author_certainty": "demonstrated",
                        "backed_by": ["exp1"],
                        "rests_on": "text",
                        "locator": {"section": "Results", "quote": "Isolated synthetic quote."},
                    }
                ],
                "citations": [],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert validate_entry(iso_dir, reg=reg) == []

    exp_dir = tmp_path / "export"
    rel_dir = tmp_path / "release"
    export_site_data([SYNTH_DISEASE], papers_root, views, exp_dir, reg=reg, release_dir=rel_dir, repo_root=REPO_ROOT)

    db_path = rel_dir / MAP_SQLITE_FILENAME
    ent_xml = a4b_feeds.build_entity_feed_xml(db_path, SYNTH_GENE_A)
    ent_entries = _parse_atom(ent_xml).findall(f"{ATOM_TAG}entry")
    assert len(ent_entries) == 50
    years_in_feed = [int(ent.findtext(f"{ATOM_TAG}published")[:4]) for ent in ent_entries]
    assert years_in_feed == sorted(years_in_feed, reverse=True)
    assert years_in_feed[0] == 1970 + 54

    # Isolated non-retracted paper returns valid 0-entry Atom feed
    iso_xml = a4b_feeds.build_paper_feed_xml(db_path, "PMC0003001")
    iso_root = _parse_atom(iso_xml)
    assert iso_root.findall(f"{ATOM_TAG}entry") == []


def test_r2_canonical_entity_curie_grammar_and_registry_terms() -> None:
    # 1. All canonical registry prefixes, bare organism IDs, and balanced-paren symbols pass
    valid_ids = [
        "AT1G08930",
        "AT5G67400",
        "FBgn0000001",
        "WBGene00000001",
        "tA(AGC)D",
        "ETS1-1",
        "ENSG00000141510",
        "ENSMUSG00000000441",
        "CHEMBL25",
        "HGNC:11998",
        "MGI:98834",
        "RGD:1234",
        "ZFIN:ZDB-GENE-990415-8",
        "SGD:S0000001",
        "WB:WBGene00000001",
        "FB:FBgn0000001",
        "WBPhenotype:0000001",
        "UniProt:P04637",
        "CONCEPT:ABC_1",
        "DEF:XYZ.2",
        "SIG:SIG-1",
        "MONDO:0001734",
        "UBERON:0002107",
        "CL:0000001",
        "MP:0000001",
        "GO:0008150",
        "HP:0000001",
        "DOID:1234",
        "OBI:0000070",
        "EFO:0000001",
        "CHEBI:15365",
        "NCBITaxon:9606",
    ]
    for cid in valid_ids:
        assert a4b_feeds.validate_entity_curie(cid) == cid

    invalid_ids = [
        "",
        "UNRESOLVED:TP53",
        "PENDING:123",
        "MONDO:123",
        "CHEBI:abc",
        "NCBITaxon:human",
        "foo:bar",
        "gene:TP53",
        "perturbation:knockout gene:TP53",
        "gene_set:msigdb:HALLMARK_P53",
        "A..B",
        "../etc/passwd",
        "a/b",
        "a\\b",
        "a;b",
        "a'b",
        'a"b',
        "bad curie",
        "bad\ncurie",
        "bad\x00curie",
        "TP53\u00e9",
        "A" * 65,
    ]
    for bad in invalid_ids:
        with pytest.raises(a4b_feeds.InvalidFeedIdError):
            a4b_feeds.validate_entity_curie(bad)

    # 2. Verify a4b.feeds remains importable without fastapi (static GitHub Pages build)
    isolated = (
        "import sys; sys.modules['fastapi'] = None; "
        f"sys.path.insert(0, {str(REPO_ROOT / 'src')!r}); "
        "import a4b.feeds as f; "
        "assert f.validate_entity_curie('AT1G08930') == 'AT1G08930'"
    )
    subprocess.run([sys.executable, "-I", "-c", isolated], check=True)

    # 3. Verify every term in registry_v1.sqlite passes when present
    reg_db = REPO_ROOT / "registry" / "build" / "registry_v1.sqlite"
    if reg_db.is_file():
        rconn = sqlite3.connect(f"file:{reg_db}?mode=ro", uri=True)
        try:
            terms = [str(r[0]) for r in rconn.execute("SELECT id FROM terms")]
        finally:
            rconn.close()
        assert len(terms) > 600_000
        bad_terms = []
        for tid in terms:
            try:
                a4b_feeds.validate_entity_curie(tid)
            except a4b_feeds.InvalidFeedIdError:
                bad_terms.append(tid)
        assert bad_terms == []


def test_r2_evidence_summary_null_and_no_scan_c_and_non_perturbation_title(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    # Use a chemical entity CHEBI:15365 appearing both as a direct chemical node and as a perturbation node
    with_synth_ot_registry(reg)
    reg._seed["CHEBI:15365"] = {"id": "CHEBI:15365", "type": "chemical", "name": "aspirin", "synonyms": []}
    reg._get_cache.pop("CHEBI:15365", None)

    def _write_chem_paper(pid: str, *, as_perturbation: bool, obj_id: str, obj_label: str, year: int) -> Path:
        dest = papers_root / pid[:7] / pid
        dest.mkdir(parents=True, exist_ok=True)
        head = {"schema_version": "0.4", "paper_id": pid}
        (dest / "paper.yaml").write_text(
            yaml.safe_dump(
                {
                    **head,
                    "registry_version": "2026.12.ensembl-verified-v0.2",
                    "kind": "research",
                    "pmid": "99998001",
                    "pmcid": pid,
                    "doi": f"10.1234/fake.{pid.lower()}",
                    "title": f"Chemical test {pid}",
                    "year": year,
                    "journal": "Journal of Synthetic Tests",
                    "access_status": "open_access_reuse",
                    "license": "CC-BY-4.0",
                    "retracted": False,
                    "provenance": {"contributor": "test_contrib", "agent": "a", "model": "m"},
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        (dest / "experiments.yaml").write_text(
            yaml.safe_dump(
                {
                    **head,
                    "models": [],
                    "contexts": [
                        {
                            "context_id": "ctx1",
                            "taxon": HUMAN,
                            "anatomy": [],
                            "cell_type": [],
                            "model_system": "human_in_vivo",
                            "sex": "not_reported",
                            "age_or_stage": "not_reported",
                        }
                    ],
                    "experiments": [
                        {
                            "experiment_id": "exp1",
                            "locator": "Fig 1",
                            "assay": "UNRESOLVED:FAKE",
                            "design": "controlled_laboratory_experiment",
                            "context_id": "ctx1",
                            "reported_n": "not_reported",
                            "reported_unit": "not_reported",
                            "data_availability": {"kind": "not_deposited", "accession_or_file": None},
                        }
                    ],
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        if as_perturbation:
            subj: dict[str, Any] = {
                "action": "treatment",
                "entity": {"kind": "chemical", "label": "aspirin", "id": "CHEBI:15365"},
            }
            obj: dict[str, Any] = {"kind": "rna", "label": obj_label, "id": obj_id}
            pred = "increases"
        else:
            subj = {"kind": "chemical", "label": "aspirin", "id": "CHEBI:15365"}
            obj = {"kind": "disease", "label": "synthetic fixture condition A", "id": SYNTH_DISEASE}
            pred = "differs_between"
        (dest / "claims.yaml").write_text(
            yaml.safe_dump(
                {
                    **head,
                    "claims": [
                        {
                            "claim_id": "c01",
                            "subject": subj,
                            "predicate": pred,
                            "object": obj,
                            "direction": "increase",
                            "comparison": {"type": "two_group", "comparator": {"label": "control"}},
                            "context_id": "ctx1",
                            "significance": "significant",
                            "claim_type": "qualitative_result",
                            "asserted_strength": "associational",
                            "author_certainty": "demonstrated",
                            "backed_by": ["exp1"],
                            "rests_on": "text",
                            "locator": {"section": "Results", "quote": f"Quote {pid}."},
                        }
                    ],
                    "citations": [],
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        return dest

    e1 = _write_chem_paper("PMC0004001", as_perturbation=True, obj_id=SYNTH_GENE_A, obj_label="SYNTH_GENE_A", year=2024)
    e2 = _write_chem_paper("PMC0004002", as_perturbation=False, obj_id=SYNTH_GENE_B, obj_label="SYNTH_GENE_B", year=2025)
    assert validate_entry(e1, reg=reg) == []
    assert validate_entry(e2, reg=reg) == []

    exp_dir = tmp_path / "export"
    rel_dir = tmp_path / "release"
    export_site_data([SYNTH_DISEASE], papers_root, views, exp_dir, reg=reg, release_dir=rel_dir, repo_root=REPO_ROOT)
    db_path = rel_dir / MAP_SQLITE_FILENAME

    # Finding 2: claims.evidence_summary must be NULL on all rows
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        non_null = conn.execute(
            "SELECT COUNT(*) FROM claims WHERE evidence_summary IS NOT NULL AND TRIM(evidence_summary) != ''"
        ).fetchone()[0]
        assert non_null == 0

    # Finding 6: verify non-perturbation node wins even when 'perturbation:...' sorts before 'rna:...'
    pref_db = tmp_path / "pref_title.sqlite"
    shutil.copyfile(db_path, pref_db)
    with sqlite3.connect(pref_db) as pconn:
        pconn.execute(
            "UPDATE nodes SET node_id = 'rna:CHEBI:15365' WHERE node_id = 'chemical:CHEBI:15365'"
        )
        pconn.execute(
            "UPDATE claims SET subject_id = 'rna:CHEBI:15365' WHERE subject_id = 'chemical:CHEBI:15365'"
        )
        # Also test Finding 7: context_json with bare string "disease"
        pconn.execute(
            "UPDATE claims SET context_json = ? WHERE paper_id = 'PMC0004002'",
            (json.dumps({"disease": SYNTH_DISEASE}),),
        )
        pconn.commit()

    ent_xml = a4b_feeds.build_entity_feed_xml(pref_db, "CHEBI:15365")
    ent_root = _parse_atom(ent_xml)
    assert ent_root.findtext(f"{ATOM_TAG}title") == "Agents for Biology — Entity: aspirin (CHEBI:15365)"
    ent_entries = ent_root.findall(f"{ATOM_TAG}entry")
    assert len(ent_entries) == 2
    assert any(
        f"/disease/?id=MONDO%3A9999001" in (ent.findtext(f"{ATOM_TAG}summary") or "")
        for ent in ent_entries
    )

    # Finding 3: EXPLAIN QUERY PLAN for multi-node entity & watched paper has ZERO SCAN c
    plan_conn = sqlite3.connect(f"file:{pref_db}?mode=ro", uri=True)
    try:
        select_sql = a4b_feeds._claim_select_sql(plan_conn)
        ent_sql = f"""
            EXPLAIN QUERY PLAN
            WITH matched_claims(claim_id) AS (
                SELECT claim_id FROM claims WHERE subject_id IN (?, ?)
                UNION
                SELECT claim_id FROM claims WHERE object_id IN (?, ?)
            )
            {select_sql}
            JOIN matched_claims mc ON mc.claim_id = c.claim_id
        """
        ent_plan = "\n".join(
            str(r[3])
            for r in plan_conn.execute(
                ent_sql,
                ["perturbation:treatment chemical:CHEBI:15365", "rna:CHEBI:15365"] * 2,
            )
        )
        assert "SCAN c" not in ent_plan
        assert "SCAN claims" not in ent_plan

        paper_sql = f"""
            EXPLAIN QUERY PLAN
            WITH matched_claims(claim_id) AS (
                SELECT claim_id FROM claims WHERE link_key IN (?) AND paper_id != ?
                UNION
                SELECT claim_id FROM claims WHERE subject_id IN (?, ?) AND paper_id != ?
                UNION
                SELECT claim_id FROM claims WHERE object_id IN (?, ?) AND paper_id != ?
            )
            {select_sql}
            JOIN matched_claims mc ON mc.claim_id = c.claim_id
            WHERE c.paper_id != ?
        """
        paper_plan = "\n".join(
            str(r[3])
            for r in plan_conn.execute(
                paper_sql,
                [
                    "lk_dummy",
                    "PMC0004001",
                    "perturbation:treatment chemical:CHEBI:15365",
                    "rna:CHEBI:15365",
                    "PMC0004001",
                    "perturbation:treatment chemical:CHEBI:15365",
                    "rna:CHEBI:15365",
                    "PMC0004001",
                    "PMC0004001",
                ],
            )
        )
        assert "SCAN c" not in paper_plan
        assert "SCAN claims" not in paper_plan
    finally:
        plan_conn.close()

    # Check watched paper actually finds PMC0004002 via shared CHEBI:15365 across perturbation & rna nodes
    pap_xml = a4b_feeds.build_paper_feed_xml(pref_db, "PMC0004001")
    pap_entries = _parse_atom(pap_xml).findall(f"{ATOM_TAG}entry")
    assert len(pap_entries) == 1
    assert "PMC0004002" in (pap_entries[0].findtext(f"{ATOM_TAG}title") or "")


def test_r2_forged_etag_404_and_static_sqlite_doi_parity(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    papers_root = tmp_path / "papers"
    e1 = _write_paper_entry(papers_root, "PMC0005001", year=2025)
    e2 = _write_paper_entry(
        papers_root,
        "PMC0005002",
        subject_id=SYNTH_GENE_B,
        subject_label="SYNTH_GENE_B",
        year=2024,
    )
    assert validate_entry(e1, reg=reg) == []
    assert validate_entry(e2, reg=reg) == []

    exp_dir = tmp_path / "export"
    rel_dir = tmp_path / "release"
    export_site_data(
        [SYNTH_DISEASE],
        papers_root,
        views,
        exp_dir,
        reg=reg,
        repo_root=REPO_ROOT,
    )
    build_map_sqlite_release(
        exp_dir,
        rel_dir,
        papers_root=papers_root,
        repo_root=REPO_ROOT,
        reg=reg,
        built_at="2026-12-08T12:00:00Z",
        build_commit="abcdef1",
    )

    # Finding 5: load_checked_export includes normalized doi and static all.xml matches SQLite all.xml identically
    loaded = web_build.load_checked_export(exp_dir, REPO_ROOT)
    assert [p.get("doi") for p in loaded["papers"]] == [
        "10.1234/fake.pmc0005001",
        "10.1234/fake.pmc0005002",
    ]

    site_dir = tmp_path / "site_out"
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-08T12:00:00Z",
        site_url="https://agents4bio.com",
        papers_root=papers_root,
    )
    static_all = (site_dir / "feeds" / "all.xml").read_bytes()
    sqlite_all = a4b_feeds.build_all_feed_xml_from_sqlite(
        rel_dir / MAP_SQLITE_FILENAME, site_url="https://agents4bio.com"
    )
    assert static_all == sqlite_all
    assert b"DOI: 10.1234/fake.pmc0005001" in static_all
    assert b"DOI: 10.1234/fake.pmc0005002" in static_all

    # Finding 4: Forged If-None-Match on non-existent targets must return 404, never 304
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    shutil.copytree(site_dir, bundle_dir / "site")
    shutil.copytree(rel_dir, bundle_dir / "map")
    client = TestClient(create_app(bundle_dir))
    commit = a4b_feeds.read_build_commit(bundle_dir / "map" / MAP_SQLITE_FILENAME)[0]

    for missing_route in (
        "/feeds/entity/HGNC:9999999.xml",
        "/feeds/paper/PMC9999999.xml",
        "/feeds/paper/PMC0000001.xml",
        "/feeds/disease/MONDO:1234567.xml",
    ):
        forged_etag = a4b_feeds.compute_feed_etag(commit, missing_route)
        r = client.get(missing_route, headers={"If-None-Match": forged_etag})
        assert r.status_code == 404, f"{missing_route} with forged ETag returned {r.status_code}"
        assert r.json() == {"error": "feed target not found"}
        assert r.headers["cache-control"] == "no-store"

    # Existing paper/disease with matching If-None-Match still returns 304 without running full feed builders
    for existing_route, builder_attr in (
        ("/feeds/paper/PMC0005001.xml", "a4b.server.build_paper_feed_xml"),
        (f"/feeds/disease/{SYNTH_DISEASE}.xml", "a4b.server.build_disease_feed_xml"),
    ):
        ok_resp = client.get(existing_route)
        assert ok_resp.status_code == 200
        with monkeypatch.context() as mp:
            def _boom(*_a: Any, **_kw: Any) -> bytes:
                raise AssertionError(f"full builder should not run on 304 for {existing_route}")

            mp.setattr(builder_attr, _boom)
            r304 = client.get(existing_route, headers={"If-None-Match": ok_resp.headers["etag"]})
            assert r304.status_code == 304
            assert r304.content == b""


def test_r2_js_entity_curie_and_app_copy_execcommand_fallback() -> None:
    node_bin = shutil.which("node")
    if node_bin is None:
        cand = Path.home() / ".conda" / "envs" / "a4b_node" / "bin" / "node"
        if cand.is_file():
            node_bin = str(cand)
    if node_bin is None:
        pytest.skip("node binary not available")

    map_js = (REPO_ROOT / "web" / "assets" / "map_network.js").read_text(encoding="utf-8")
    app_js = (REPO_ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")

    # Verify extractEntityCurie handles AT*, FB*, WB*, tA(AGC)D, MGI:, perturbation:* and rejects invalid
    m_curie = re.search(
        r"var ENTITY_CURIE_MAX_LEN[\s\S]*?function extractEntityCurie\(sel\)\s*\{[\s\S]*?\n  \}",
        map_js,
    )
    assert m_curie is not None
    node_script_map = f"""
{m_curie.group(0)}
const assert = require('assert');
assert.strictEqual(extractEntityCurie({{hasReg: true, key: 'AT1G08930'}}), 'AT1G08930');
assert.strictEqual(extractEntityCurie({{hasReg: true, key: 'FBgn0000001'}}), 'FBgn0000001');
assert.strictEqual(extractEntityCurie({{hasReg: true, key: 'WBGene00000001'}}), 'WBGene00000001');
assert.strictEqual(extractEntityCurie({{hasReg: true, key: 'tA(AGC)D'}}), 'tA(AGC)D');
assert.strictEqual(extractEntityCurie({{hasReg: true, key: 'MGI:98834'}}), 'MGI:98834');
assert.strictEqual(extractEntityCurie({{hasReg: true, key: 'UniProt:P04637'}}), 'UniProt:P04637');
assert.strictEqual(extractEntityCurie({{hasReg: true, key: 'treatment chemical:CHEBI:15365'}}), 'CHEBI:15365');
assert.strictEqual(extractEntityCurie({{hasReg: true, key: 'knockout gene:AT1G08930'}}), 'AT1G08930');
assert.strictEqual(extractEntityCurie({{hasReg: true, key: 'UNRESOLVED:TP53'}}), '');
assert.strictEqual(extractEntityCurie({{hasReg: true, key: 'PENDING:123'}}), '');
assert.strictEqual(extractEntityCurie({{hasReg: true, key: 'foo:bar'}}), '');
assert.strictEqual(extractEntityCurie({{hasReg: true, key: 'A..B'}}), '');
assert.strictEqual(extractEntityCurie({{hasReg: false, key: 'AT1G08930'}}), '');
console.log('MAP_JS_OK');
"""
    proc_map = subprocess.run([node_bin, "-e", node_script_map], capture_output=True, text=True, check=True)
    assert "MAP_JS_OK" in proc_map.stdout

    # Verify app.js copyUrlWithFeedback falls back to document.execCommand('copy') when navigator.clipboard is absent
    m_copy = re.search(
        r"function copyUrlWithFeedback\(btn, text\)\s*\{[\s\S]*?\n    \}",
        app_js,
    )
    assert m_copy is not None
    node_script_app = f"""
const assert = require('assert');
let copiedExec = false;
let appended = [];
let removed = [];
const btn = {{
  textContent: 'Copy feed URL',
  classList: {{
    classes: new Set(),
    add(c) {{ this.classes.add(c); }},
    remove(c) {{ this.classes.delete(c); }}
  }}
}};
const navigator = {{}};
const document = {{
  body: {{
    appendChild(el) {{ appended.push(el); }},
    removeChild(el) {{ removed.push(el); }}
  }},
  createElement(tag) {{
    return {{
      tag,
      value: '',
      style: {{}},
      setAttribute() {{}},
      select() {{}}
    }};
  }},
  execCommand(cmd) {{
    if (cmd === 'copy') {{
      copiedExec = true;
      return true;
    }}
    return false;
  }}
}};
{m_copy.group(0)}
copyUrlWithFeedback(btn, 'https://agents4bio.com/feeds/disease/MONDO:0001734.xml');
assert.strictEqual(copiedExec, true);
assert.strictEqual(appended.length, 1);
assert.strictEqual(appended[0].value, 'https://agents4bio.com/feeds/disease/MONDO:0001734.xml');
assert.strictEqual(removed.length, 1);
assert.strictEqual(btn.textContent, 'Copied!');
assert.strictEqual(btn.classList.classes.has('is-copied'), true);
console.log('APP_JS_OK');
"""
    proc_app = subprocess.run([node_bin, "-e", node_script_app], capture_output=True, text=True, check=True)
    assert "APP_JS_OK" in proc_app.stdout


@pytest.mark.slow
def test_r2_real_corpus_all_entities_200_and_static_sqlite_parity(tmp_path: Path) -> None:
    if not (REPO_ROOT / "papers").is_dir() or not (REPO_ROOT / "imports" / "open_targets_open_core").is_dir():
        pytest.skip("real corpus papers/ or imports/open_targets_open_core/ not present")
    if not (REPO_ROOT / "registry" / "build" / "registry_v1.sqlite").is_file():
        pytest.skip("registry_v1.sqlite not present")

    from a4b import compiler as a4b_compiler
    from a4b import diseases as a4b_diseases

    folders = a4b_diseases.load_disease_folders(REPO_ROOT)
    curies = a4b_diseases.load_disease_curies(REPO_ROOT)
    src_dirs = [REPO_ROOT / "imports" / "open_targets_open_core" / d for d in folders]
    views_real = tmp_path / "views_real"
    a4b_compiler.materialize_open_core_views(src_dirs, views_real)

    reg_real = Registry.load(REPO_ROOT)
    exp_dir = tmp_path / "exp_real"
    rel_dir = tmp_path / "rel_real"
    export_site_data(
        curies,
        REPO_ROOT / "papers",
        views_real,
        exp_dir,
        reg=reg_real,
        repo_root=REPO_ROOT,
    )
    build_map_sqlite_release(
        exp_dir,
        rel_dir,
        papers_root=REPO_ROOT / "papers",
        repo_root=REPO_ROOT,
        reg=reg_real,
        built_at="2026-12-08T12:00:00Z",
        build_commit="abcdef1",
    )
    db_path = rel_dir / MAP_SQLITE_FILENAME

    site_dir = tmp_path / "site_real"
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-08T12:00:00Z",
        site_url="https://agents4bio.com",
        papers_root=REPO_ROOT / "papers",
    )
    bundle_dir = tmp_path / "bundle_real"
    bundle_dir.mkdir()
    shutil.copytree(site_dir, bundle_dir / "site")
    shutil.copytree(rel_dir, bundle_dir / "map")
    client = TestClient(create_app(bundle_dir))

    # Every distinct registry_id in real corpus (231/231) returns HTTP 200 valid Atom XML
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        reg_ids = [
            str(r[0])
            for r in conn.execute(
                "SELECT DISTINCT registry_id FROM nodes WHERE registry_id IS NOT NULL ORDER BY registry_id"
            )
        ]
        assert conn.execute(
            "SELECT COUNT(*) FROM claims WHERE evidence_summary IS NOT NULL AND TRIM(evidence_summary) != ''"
        ).fetchone()[0] == 0

    assert len(reg_ids) >= 231
    for rid in reg_ids:
        resp = client.get(f"/feeds/entity/{rid}.xml")
        assert resp.status_code == 200, f"{rid} returned {resp.status_code}: {resp.text}"
        _parse_atom(resp.content)

    # Static /feeds/all.xml matches SQLite /feeds/all.xml identically (including all DOIs)
    static_all = (site_dir / "feeds" / "all.xml").read_bytes()
    sqlite_all = a4b_feeds.build_all_feed_xml_from_sqlite(db_path, site_url="https://agents4bio.com")
    assert static_all == sqlite_all

    paper_dois: dict[str, str] = {}
    for p_yaml in (REPO_ROOT / "papers").rglob("paper.yaml"):
        p_doc = yaml.safe_load(p_yaml.read_text(encoding="utf-8"))
        clean_doi = a4b_feeds._clean_text(p_doc.get("doi")) if isinstance(p_doc, dict) else ""
        if isinstance(p_doc, dict) and isinstance(p_doc.get("paper_id"), str) and clean_doi:
            paper_dois[p_doc["paper_id"]] = clean_doi

    all_entries = _parse_atom(static_all).findall(f"{ATOM_TAG}entry")
    assert 21 <= len(all_entries) <= a4b_feeds.FEED_MAX_ENTRIES
    feed_paper_ids = [
        eid.rsplit(":paper/", 1)[1]
        for ent in all_entries
        if (eid := (ent.findtext(f"{ATOM_TAG}id") or "")) and ":paper/" in eid
    ]
    expected_dois = sum(1 for pid in feed_paper_ids if pid in paper_dois)
    assert expected_dois >= 21
    static_text = static_all.decode("utf-8")
    assert static_text.count("DOI: ") == expected_dois
    for pid in feed_paper_ids:
        if pid in paper_dois:
            assert f"DOI: {paper_dois[pid]}" in static_text


def test_r2_fable_f1_f3_f4_f5_hardening_and_mutant_kills(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. F1: Noncharacters (U+FFFE, U+FFFF, U+1FFFF) and lone surrogates (\uD800) are stripped cleanly
    bad_label = "Label\uFFFE\uFFFF\U0001FFFF\ud800End"
    assert a4b_feeds._clean_text(bad_label) == "LabelEnd"
    assert a4b_feeds._xml_text(bad_label) == "LabelEnd"
    export_bad = {
        "papers": [{"paper_id": "PMC9000001", "title": "Title \ud800 \ufffe \uffff", "year": 2024, "claims_in_paper": 1}],
        "claims_map": {"nodes": [], "links": []},
    }
    all_bad = a4b_feeds.build_all_feed_xml_from_export(export_bad, built_at="2026-12-09 00:00 UTC")
    _parse_atom(all_bad)

    # 2. F5: Context-only disease enters claim_diseases and disease feed; static git timestamps order feed;
    #        mode=ro rejects writes; default 250ms SQLite deadline triggers; parameter binding resists quotes.
    repo = tmp_path / "git_papers_repo"
    papers_root = repo / "papers"
    papers_root.mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "user@example.org"], cwd=repo, check=True)

    # Claim with non-disease endpoints (SYNTH_GENE_A -> SYNTH_GENE_B) and SYNTH_DISEASE only in context.disease
    e_ctx = _write_paper_entry(
        papers_root,
        "PMC0006001",
        subject_id=SYNTH_GENE_A,
        subject_label="SYNTH_GENE_A",
        object_id=SYNTH_GENE_B,
        object_label="SYNTH_GENE_B",
        object_kind="rna",
        predicate="increases",
        year=2019,
        context_disease=[{"kind": "disease", "label": "synthetic fixture condition A", "id": SYNTH_DISEASE}],
    )
    e_newer_year = _write_paper_entry(
        papers_root,
        "PMC0006002",
        subject_id=SYNTH_GENE_C,
        subject_label="SYNTH_GENE_C",
        year=2024,
    )
    assert validate_entry(e_ctx, reg=reg) == []
    assert validate_entry(e_newer_year, reg=reg) == []

    # Commit older-year PMC0006001 with a newer git timestamp than PMC0006002
    subprocess.run(["git", "add", "papers/PMC0006/PMC0006001"], cwd=repo, check=True)
    env_git = {
        **os.environ,
        "GIT_AUTHOR_DATE": "2026-11-22T10:15:00Z",
        "GIT_COMMITTER_DATE": "2026-11-22T10:15:00Z",
    }
    subprocess.run(["git", "commit", "-m", "Add PMC0006001"], cwd=repo, env=env_git, check=True, capture_output=True)

    exp_dir = tmp_path / "export"
    rel_dir = tmp_path / "release"
    export_site_data([SYNTH_DISEASE], papers_root, views, exp_dir, reg=reg, release_dir=rel_dir, repo_root=REPO_ROOT)
    db_path = rel_dir / MAP_SQLITE_FILENAME

    site_dir = tmp_path / "site"
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-09 00:00 UTC",
        site_url="https://agents4bio.com",
        papers_root=papers_root,
    )
    all_entries = _parse_atom((site_dir / "feeds" / "all.xml").read_bytes()).findall(f"{ATOM_TAG}entry")
    assert all_entries[0].findtext(f"{ATOM_TAG}id") == "tag:agents4bio.com,2026:paper/PMC0006001"
    assert all_entries[0].findtext(f"{ATOM_TAG}updated") == "2026-11-22T10:15:00Z"

    # Context-only claim is in claim_diseases and disease feed
    dis_xml = a4b_feeds.build_disease_feed_xml(db_path, SYNTH_DISEASE)
    dis_entries = _parse_atom(dis_xml).findall(f"{ATOM_TAG}entry")
    dis_ids = {ent.findtext(f"{ATOM_TAG}id") for ent in dis_entries}
    assert "tag:agents4bio.com,2026:claim/PMC0006001.c01" in dis_ids
    for ent in dis_entries:
        sum_el = ent.find(f"{ATOM_TAG}summary")
        assert sum_el is not None and sum_el.attrib.get("type") == "text"

    # Read-only open refuses writes; parameterized node lookup resists quote strings; default 250ms deadline fires
    ro_conn = a4b_feeds._open_ro_sqlite(db_path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro_conn.execute("CREATE TABLE must_fail (x INT)")
        with pytest.raises(a4b_feeds.FeedNotFoundError):
            a4b_feeds._fetch_entity_node_rows(ro_conn, "x' OR '1'='1")
        assert a4b_feeds.SQLITE_TIMEOUT_MS == 250
        t0 = time.monotonic()
        with pytest.raises(sqlite3.OperationalError) as exc_info:
            ro_conn.execute(
                "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM cnt) SELECT COUNT(*) FROM cnt"
            ).fetchone()
        assert "interrupt" in str(exc_info.value).lower()
        assert time.monotonic() - t0 < 1.5
    finally:
        ro_conn.close()

    # 3. F3: SQL LIMIT 50 bounds _claim_row_to_entry conversions to <= 50 even when > 50 claims exist
    with sqlite3.connect(db_path) as wconn:
        # Inject XML-invalid noncharacters into node label to test dynamic XML safety
        wconn.execute("UPDATE nodes SET label = ? WHERE registry_id = ?", ("Label\uFFFE\uFFFF\U0001FFFFEnd", SYNTH_GENE_A))
        wconn.commit()
    _parse_atom(a4b_feeds.build_entity_feed_xml(db_path, SYNTH_GENE_A))

    # Build a DB with 65 claims (> FEED_MAX_ENTRIES=50) on SYNTH_GENE_A and count _claim_row_to_entry calls
    big_papers = tmp_path / "big_papers"
    for idx in range(65):
        _write_paper_entry(big_papers, f"PMC0007{idx:03d}", subject_id=SYNTH_GENE_A, year=1900 + idx)
    big_exp = tmp_path / "big_exp"
    big_rel = tmp_path / "big_rel"
    export_site_data([SYNTH_DISEASE], big_papers, views, big_exp, reg=reg, release_dir=big_rel, repo_root=REPO_ROOT)
    big_db = big_rel / MAP_SQLITE_FILENAME

    calls = {"n": 0}
    orig_conv = a4b_feeds._claim_row_to_entry

    def _counting_conv(*a: Any, **kw: Any) -> Any:
        calls["n"] += 1
        return orig_conv(*a, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(a4b_feeds, "_claim_row_to_entry", _counting_conv)
        for builder, arg in (
            (a4b_feeds.build_entity_feed_xml, SYNTH_GENE_A),
            (a4b_feeds.build_disease_feed_xml, SYNTH_DISEASE),
            (a4b_feeds.build_paper_feed_xml, "PMC0007000"),
        ):
            calls["n"] = 0
            out_xml = builder(big_db, arg)
            _parse_atom(out_xml)
            assert calls["n"] <= a4b_feeds.FEED_MAX_ENTRIES

    # 4. F4: If-None-Match: * returns 304 on existing feeds and 404 on missing feeds
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    shutil.copytree(site_dir, bundle_dir / "site")
    shutil.copytree(rel_dir, bundle_dir / "map")
    client = TestClient(create_app(bundle_dir))
    assert client.get(f"/feeds/entity/{SYNTH_GENE_A}.xml", headers={"If-None-Match": "*"}).status_code == 304
    assert client.get("/feeds/entity/HGNC:8888888.xml", headers={"If-None-Match": "*"}).status_code == 404

    # 5. F5: Node DOM-stub tests for /health gating in paper_viewer.js and app.js
    node_bin = shutil.which("node") or str(Path.home() / ".conda" / "envs" / "a4b_node" / "bin" / "node")
    if not Path(node_bin).is_file():
        pytest.skip("node binary not available")

    pv_js = (REPO_ROOT / "web" / "assets" / "paper_viewer.js").read_text(encoding="utf-8")
    app_js = (REPO_ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")

    m_pv = re.search(
        r"var _dynamicFeedsCache = null;[\s\S]*?function injectWatchHeadLink\(paperId\)\s*\{[\s\S]*?\n  \}",
        pv_js,
    )
    assert m_pv is not None
    m_app = re.search(
        r"\(function \(\) \{\s*var slots = Array\.prototype\.slice\.call\(document\.querySelectorAll\('\[data-disease-feed-slot\]'\)\)[\s\S]*?\n  \}\)\(\);",
        app_js,
    )
    assert m_app is not None

    node_gate_script = f"""
const assert = require('assert');
function makeDoc(slots) {{
  const headLinks = [];
  const head = {{
    querySelector() {{ return null; }},
    appendChild(el) {{ headLinks.push(el); }}
  }};
  const doc = {{
    readyState: 'complete',
    head,
    body: {{ appendChild() {{}}, removeChild() {{}} }},
    _headLinks: headLinks,
    createElement(tag) {{
      return {{
        tag,
        children: [],
        attrs: {{}},
        className: '',
        textContent: '',
        hidden: false,
        setAttribute(k, v) {{ this.attrs[k] = v; }},
        appendChild(c) {{ this.children.push(c); }},
        addEventListener() {{}}
      }};
    }},
    querySelectorAll(sel) {{
      if (sel === '[data-disease-feed-slot]') return slots;
      return [];
    }},
    querySelector() {{ return null; }},
    addEventListener() {{}}
  }};
  return doc;
}}

async function run() {{
  const pvSnippet = {json.dumps(m_pv.group(0))};
  for (const statusVal of ['degraded', 'ok']) {{
    const doc = makeDoc([]);
    const win = {{
      location: {{ protocol: 'https:' }},
      fetch: async () => ({{ ok: true, status: 200, json: async () => ({{ status: statusVal }}) }})
    }};
    const fn = new Function('window', 'document', 'PMCID_RE', pvSnippet + '; return {{ probeDynamicFeeds, injectWatchHeadLink }};');
    const api = fn(win, doc, /^PMC[0-9]{{1,12}}$/);
    await new Promise((resolve) => {{
      api.probeDynamicFeeds((enabled) => {{
        if (enabled) api.injectWatchHeadLink('PMC10348954');
        assert.strictEqual(doc._headLinks.length, statusVal === 'ok' ? 1 : 0);
        resolve();
      }});
    }});
  }}

  const appSnippet = {json.dumps(m_app.group(0))};
  for (const statusVal of ['degraded', 'ok']) {{
    const slot = {{
      hidden: true,
      children: [],
      getAttribute(k) {{
        if (k === 'data-disease-id') return 'MONDO:0001734';
        if (k === 'data-site-url') return 'https://agents4bio.com';
        return '';
      }},
      appendChild(c) {{ this.children.push(c); }}
    }};
    const doc = makeDoc([slot]);
    const win = {{
      location: {{ protocol: 'https:' }},
      sessionStorage: {{ getItem() {{ return null; }}, setItem() {{}} }},
      fetch: async () => ({{ ok: true, status: 200, json: async () => ({{ status: statusVal }}) }})
    }};
    const fnApp = new Function('window', 'document', 'navigator', appSnippet);
    fnApp(win, doc, {{}});
    await new Promise((r) => setTimeout(r, 20));
    assert.strictEqual(slot.hidden, statusVal !== 'ok');
    assert.strictEqual(slot.children.length, statusVal === 'ok' ? 2 : 0);
  }}
  console.log('GATE_TESTS_OK');
}}
run();
"""
    proc_gate = subprocess.run([node_bin, "-e", node_gate_script], capture_output=True, text=True, check=True)
    assert "GATE_TESTS_OK" in proc_gate.stdout
