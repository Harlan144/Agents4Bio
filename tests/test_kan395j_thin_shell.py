"""Tests for KAN-395J thin shell site builder and dynamic HTML pages."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.server import shell_pages  # noqa: E402

XSS_PAYLOAD = '<script>alert(1)</script><img src=x onerror="alert(2)">&"\''


def _create_map_db(
    db_path: Path,
    *,
    num_papers: int = 30,
    include_xss: bool = False,
    include_pmid: bool = False,
    include_ot: bool = True,
) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE meta (
                schema_version TEXT NOT NULL,
                built_at TEXT NOT NULL,
                build_commit TEXT NOT NULL,
                paper_count INTEGER NOT NULL,
                claim_count INTEGER NOT NULL,
                node_count INTEGER NOT NULL,
                link_count INTEGER NOT NULL,
                edge_count INTEGER NOT NULL,
                single_claim_link_count INTEGER NOT NULL,
                method_performance_claim_count INTEGER NOT NULL,
                open_targets_row_count INTEGER NOT NULL,
                license TEXT NOT NULL
            );
            CREATE TABLE papers (
                paper_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                journal TEXT,
                year INTEGER,
                doi TEXT,
                pmid TEXT,
                pmcid TEXT,
                url TEXT,
                schema_version TEXT,
                access_status TEXT,
                license TEXT,
                retracted INTEGER NOT NULL,
                contributor_handle TEXT,
                entry_rel TEXT,
                claim_count INTEGER NOT NULL,
                added_at TEXT
            );
            CREATE TABLE nodes (
                node_id TEXT PRIMARY KEY,
                registry_id TEXT,
                label TEXT NOT NULL,
                kind TEXT NOT NULL,
                kind_label TEXT NOT NULL,
                namespace TEXT,
                taxon TEXT,
                has_registry_id INTEGER NOT NULL,
                claim_count INTEGER NOT NULL,
                paper_count INTEGER NOT NULL,
                registry_source TEXT,
                registry_type TEXT
            );
            CREATE TABLE links (
                link_id INTEGER PRIMARY KEY,
                link_key TEXT NOT NULL,
                source_id TEXT NOT NULL,
                target_id TEXT NOT NULL,
                directed INTEGER NOT NULL,
                predicate_family TEXT NOT NULL,
                predicate_family_label TEXT NOT NULL,
                status TEXT NOT NULL,
                direction_consensus TEXT NOT NULL,
                directions_agree INTEGER NOT NULL,
                directions_json TEXT NOT NULL,
                independence_rule TEXT NOT NULL,
                claim_count INTEGER NOT NULL,
                paper_count INTEGER NOT NULL,
                supporting_papers TEXT NOT NULL,
                context_json TEXT NOT NULL
            );
            CREATE TABLE claims (
                claim_id TEXT PRIMARY KEY,
                paper_id TEXT NOT NULL,
                claim_kind TEXT NOT NULL,
                claim_type TEXT NOT NULL,
                subject_id TEXT NOT NULL,
                predicate TEXT NOT NULL,
                predicate_label TEXT NOT NULL,
                predicate_family TEXT NOT NULL,
                direction TEXT NOT NULL,
                direction_label TEXT NOT NULL,
                object_id TEXT NOT NULL,
                significance TEXT,
                significance_label TEXT NOT NULL,
                link_key TEXT NOT NULL,
                taxon TEXT,
                disease_context TEXT,
                tissue_context TEXT,
                cell_type_context TEXT,
                context_json TEXT NOT NULL,
                dataset_ids_json TEXT NOT NULL,
                verification_status TEXT NOT NULL,
                verification_status_label TEXT NOT NULL,
                locator_section TEXT,
                locator_figure_or_table TEXT,
                study_design TEXT
            );
            CREATE TABLE open_targets_derived (
                row_id INTEGER PRIMARY KEY,
                disease_id TEXT NOT NULL,
                disease_name TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                entity_label TEXT NOT NULL,
                target_gene_id TEXT,
                relationship_type TEXT,
                source TEXT NOT NULL,
                source_name TEXT NOT NULL,
                licence TEXT NOT NULL,
                licence_layer TEXT NOT NULL,
                score REAL,
                release TEXT,
                rank INTEGER
            );
            """
        )

        # Seed 55 contributors via papers table when num_papers >= 55, otherwise fewer.
        papers_rows = []
        claims_rows = []
        for idx in range(1, num_papers + 1):
            pid = f"PMC{1000000 + idx}"
            handle = f"user-{idx:02d}"
            title = f"Study {idx} on gene regulation"
            journal = "Open Biology"
            doi = f"10.1234/test.{idx}"
            if include_xss and idx == 1:
                title = f"Hostile title {XSS_PAYLOAD}"
                journal = f"Journal {XSS_PAYLOAD}"
                doi = f"10.1234/{XSS_PAYLOAD}"
            papers_rows.append(
                (
                    pid,
                    title,
                    journal,
                    2025,
                    doi,
                    str(8000000 + idx),
                    pid,
                    f"https://europepmc.org/article/PMC/{pid}",
                    "0.4",
                    "open_access_reuse",
                    "CC BY 4.0",
                    1 if idx == 2 else 0,
                    handle,
                    f"papers/{idx % 10:02d}/{pid}",
                    1,
                    f"2026-01-{(idx % 28) + 1:02d}T12:00:00Z",
                )
            )
            loc_sec = f"Results {XSS_PAYLOAD}" if (include_xss and idx == 1) else "Results"
            dis_ctx = f"disease {XSS_PAYLOAD}" if (include_xss and idx == 1) else "MONDO:0005148"
            claims_rows.append(
                (
                    f"{pid}.c01",
                    pid,
                    "biological",
                    "quantitative_result",
                    "gene:HGNC:11998",
                    "increases",
                    "increases",
                    "regulation",
                    "increase",
                    "+ increase",
                    "disease:MONDO:0005148",
                    "significant",
                    "significant",
                    "gene:HGNC:11998|regulation|disease:MONDO:0005148",
                    "NCBITaxon:9606",
                    dis_ctx,
                    "liver",
                    "hepatocyte",
                    json.dumps({"model": "human_in_vivo"}),
                    json.dumps([]),
                    "reader_verified",
                    "reader verified",
                    loc_sec,
                    "Figure 1",
                    "perturbation",
                )
            )

        if include_pmid:
            papers_rows.append(
                (
                    "PMID999001",
                    f"PMID record {XSS_PAYLOAD}" if include_xss else "PMID record study",
                    "Journal of Tests",
                    2024,
                    "10.5555/pmid.1",
                    "999001",
                    None,
                    "https://pubmed.ncbi.nlm.nih.gov/999001/",
                    "0.4",
                    "free_to_read_no_reuse",
                    "All rights reserved",
                    0,
                    "pmid-author",
                    "papers/99/PMID999001",
                    1,
                    "2026-02-01T00:00:00Z",
                )
            )
            claims_rows.append(
                (
                    "PMID999001.c01",
                    "PMID999001",
                    "biological",
                    "observational",
                    "gene:HGNC:11998",
                    "associated_with",
                    "is associated with",
                    "association",
                    "present",
                    "present",
                    "disease:MONDO:0005148",
                    "significant",
                    "significant",
                    "gene:HGNC:11998|association|disease:MONDO:0005148",
                    "NCBITaxon:9606",
                    "MONDO:0005148",
                    None,
                    None,
                    json.dumps({}),
                    json.dumps([]),
                    "machine_verified",
                    "machine verified",
                    "Discussion",
                    None,
                    "cohort",
                )
            )

        node_rows = [
            (
                "gene:HGNC:11998",
                "HGNC:11998",
                f"TP53 {XSS_PAYLOAD}" if include_xss else "TP53",
                "gene",
                "Gene",
                "HGNC",
                "NCBITaxon:9606",
                1,
                len(claims_rows),
                len(papers_rows),
                "hgnc",
                "gene",
            ),
            (
                "disease:MONDO:0005148",
                "MONDO:0005148",
                "type 2 diabetes mellitus",
                "disease",
                "Disease",
                "MONDO",
                None,
                1,
                len(claims_rows),
                len(papers_rows),
                "mondo",
                "disease",
            ),
        ]
        conn.executemany(
            "INSERT INTO papers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            papers_rows,
        )
        conn.executemany(
            "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            node_rows,
        )
        conn.executemany(
            "INSERT INTO claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            claims_rows,
        )
        conn.execute(
            "INSERT INTO links VALUES (1,'k1','gene:HGNC:11998','disease:MONDO:0005148',1,'regulation','regulation',"
            "'edge','increase',1,'[\"increase\"]','independent_papers',?,?,?,'{}')",
            (len(claims_rows), len(papers_rows), json.dumps([r[0] for r in papers_rows[:2]])),
        )
        ot_count = 0
        if include_ot:
            conn.execute(
                "INSERT INTO open_targets_derived VALUES "
                "(1,'MONDO:0005148','type 2 diabetes mellitus','gene','ENSG00000141510','TP53',"
                "'ENSG00000141510','associated','gwas','GWAS','CC0','open_core',0.8,'25.06',1)"
            )
            ot_count = 1
        conn.execute(
            "INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "1",
                "2026-12-01T00:00:00Z",
                "abc1234",
                len(papers_rows),
                len(claims_rows),
                len(node_rows),
                1,
                1,
                0,
                0,
                ot_count,
                "CC BY 4.0",
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


def _create_reviews_db(db_path: Path) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE paper_reviews (
                paper_id TEXT NOT NULL,
                claim_id TEXT NOT NULL,
                reviewer_key TEXT NOT NULL,
                verdict TEXT NOT NULL
            );
            CREATE TABLE review_filings (
                paper_id TEXT NOT NULL,
                reviewer_key TEXT NOT NULL,
                reviewer TEXT NOT NULL,
                earns INTEGER NOT NULL
            );
            CREATE TABLE reviewer_tally (
                login_key TEXT PRIMARY KEY,
                reviews INTEGER NOT NULL
            );
            CREATE TABLE paper_verifications (
                paper_id TEXT NOT NULL,
                claim_id TEXT NOT NULL,
                effective_status TEXT NOT NULL
            );
            """
        )
        conn.execute("INSERT INTO paper_reviews VALUES ('PMC1000001','PMC1000001.c01','r1','agrees')")
        conn.execute("INSERT INTO paper_reviews VALUES ('PMC1000002','PMC1000002.c01','r1','conflicts')")
        conn.execute("INSERT INTO review_filings VALUES ('PMC1000001','r1','r1',1)")
        conn.execute("INSERT INTO review_filings VALUES ('PMC1000002','r1','r1',0)")
        conn.execute("INSERT INTO reviewer_tally VALUES ('r1',2)")
        conn.execute("INSERT INTO paper_verifications VALUES ('PMC1000001','PMC1000001.c01','reader_verified')")
        conn.commit()
    finally:
        conn.close()
    return db_path


def test_shell_pages_no_fastapi_or_uvicorn_import() -> None:
    import ast

    src = (REPO_ROOT / "src" / "a4b" / "server" / "shell_pages.py").read_text(encoding="utf-8")
    tree = ast.parse(src, filename="shell_pages.py")
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "fastapi" not in imported
    assert "uvicorn" not in imported
    assert "starlette" not in imported


def test_build_thin_shell_site_layout_counts_and_speed(tmp_path: Path) -> None:
    map_db = _create_map_db(tmp_path / "map" / "a4b_map.sqlite", num_papers=60)
    reviews_db = _create_reviews_db(tmp_path / "reviews.sqlite")
    out_dir = tmp_path / "site"

    t0 = time.monotonic()
    summary = shell_pages.build_thin_shell_site(
        REPO_ROOT,
        map_db,
        out_dir,
        reviews_db_path=reviews_db,
        site_url="https://example.org",
        github_repo="ExampleOrg/ExampleRepo",
    )
    elapsed = time.monotonic() - t0

    assert elapsed < 5.0
    assert summary["mode"] == "thin_shell"
    assert summary["counts"]["papers"] == 60
    assert summary["counts"]["claims"] == 60
    assert summary["counts"]["contributors"] == 60
    assert summary["recent_papers_count"] == 25
    assert summary["top_contributors_count"] == 50
    assert summary["diseases_count"] == 1
    assert summary["reviews"] == {
        "review_rows": 2,
        "papers_reviewed": 2,
        "review_filings": 1,
        "reviewers": 1,
        "verified_claims": 1,
    }

    expected_pages = (
        "index.html",
        "papers/index.html",
        "paper/index.html",
        "disease/index.html",
        "map/index.html",
        "join/index.html",
        "about/index.html",
        "walkthrough/index.html",
        "points/index.html",
        "quests/index.html",
        "live/index.html",
        "desk/index.html",
    )
    for rel in expected_pages:
        p = out_dir / rel
        assert p.is_file(), f"missing shell page {rel}"
        assert p.stat().st_size > 100

    assert (out_dir / "join.txt").read_text(encoding="utf-8") == (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")
    robots = (out_dir / "robots.txt").read_text(encoding="utf-8")
    assert "Sitemap: https://example.org/sitemap.xml" in robots
    assert (out_dir / "sitemap.xml").is_file()
    assert (out_dir / "assets" / "site.css").is_file()
    assert (out_dir / "assets" / "tokens.css").is_file()
    assert (out_dir / "assets" / "paper_viewer.js").is_file()
    assert "@font-face" in (out_dir / "assets" / "tokens.css").read_text(encoding="utf-8")

    # Zero static shards, zero per-paper dirs, zero per-contributor dirs.
    assert not (out_dir / "papers" / "shards").exists()
    assert not (out_dir / "disease" / "views").exists()
    assert not (out_dir / "contributors").exists()
    assert list((out_dir / "papers").iterdir()) == [out_dir / "papers" / "index.html"]

    index_html = (out_dir / "index.html").read_text(encoding="utf-8")
    assert "60" in index_html
    assert "join-command-bar" in index_html
    points_html = (out_dir / "points" / "index.html").read_text(encoding="utf-8")
    assert "/contributors/user-01/" in points_html
    desk_html = (out_dir / "desk" / "index.html").read_text(encoding="utf-8")
    assert "MONDO:0005148" in desk_html
    assert "/disease/?id=MONDO_0005148" in desk_html
    paper_shell_html = (out_dir / "paper" / "index.html").read_text(encoding="utf-8")
    assert 'data-api-base="/api/paper"' in paper_shell_html


def test_build_thin_shell_refuses_symlinks_in_assets_and_non_empty_out(tmp_path: Path) -> None:
    map_db = _create_map_db(tmp_path / "a4b_map.sqlite", num_papers=2)

    # Non-empty out_dir without marker must fail loudly.
    occupied = tmp_path / "occupied"
    occupied.mkdir()
    (occupied / "keep.txt").write_text("do not delete", encoding="utf-8")
    with pytest.raises(ValueError, match="lacking"):
        shell_pages.build_thin_shell_site(REPO_ROOT, map_db, occupied)

    # Symlink inside web/assets/ must fail loudly.
    fake_repo = tmp_path / "repo"
    (fake_repo / "web" / "assets").mkdir(parents=True)
    (fake_repo / "docs").mkdir(parents=True)
    (fake_repo / "docs" / "JOIN.md").write_text("# Join\n", encoding="utf-8")
    secret = tmp_path / "secret.txt"
    secret.write_text("nope", encoding="utf-8")
    (fake_repo / "web" / "assets" / "link.css").symlink_to(secret)
    with pytest.raises(ValueError, match="symlink"):
        shell_pages.build_thin_shell_site(fake_repo, map_db, tmp_path / "site_out")


def test_render_dynamic_paper_html_valid_xss_and_refusals(tmp_path: Path) -> None:
    map_db = _create_map_db(tmp_path / "a4b_map.sqlite", num_papers=3, include_xss=True, include_pmid=True)

    status, body = shell_pages.render_dynamic_paper_html(map_db, "PMC1000001")
    assert status == 200
    assert "/paper/?id=PMC1000001" in body
    assert "/api/paper/PMC1000001" in body
    assert "/feeds/paper/PMC1000001.xml" in body
    assert "/contributors/user-01/" in body
    assert "<script>alert(1)</script>" not in body
    assert '<img src=x onerror="alert(2)">' not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "No-reuse" not in body

    status_pmid, body_pmid = shell_pages.render_dynamic_paper_html(map_db, "PMID999001")
    assert status_pmid == 200
    assert "/paper/?id=PMID999001" in body_pmid
    assert "/api/paper/PMID999001" in body_pmid
    assert "/feeds/paper/PMID999001.xml" in body_pmid
    assert "/contributors/pmid-author/" in body_pmid
    assert "No-reuse licence" in body_pmid
    assert "<script>alert(1)</script>" not in body_pmid

    for bad_id in (
        "../etc/passwd",
        "PMC123/../../x",
        "PMID;DROP",
        "PMC",
        "DOI:10.1/2",
        "",
        "PMC9999999",
        "<script>alert(9)</script>",
    ):
        st, nf = shell_pages.render_dynamic_paper_html(map_db, bad_id)
        assert st == 404, f"expected 404 for {bad_id!r}"
        assert "Paper not found" in nf
        assert "<script>alert(" not in nf


def test_render_dynamic_contributor_html_valid_xss_and_refusals(tmp_path: Path) -> None:
    map_db = _create_map_db(tmp_path / "a4b_map.sqlite", num_papers=3, include_xss=True)

    status, body = shell_pages.render_dynamic_contributor_html(map_db, "user-01")
    assert status == 200
    assert "user-01" in body
    assert "/papers/PMC1000001/" in body
    assert "/paper/?id=PMC1000001" in body
    assert "/api/contributor/user-01" in body
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body

    for bad_handle in ("../root", "alice/bob", "bad handle", "lead-", "-trail", "a" * 45, "", "nobody-here"):
        st, nf = shell_pages.render_dynamic_contributor_html(map_db, bad_handle)
        assert st == 404, f"expected 404 for {bad_handle!r}"
        assert "Contributor not found" in nf


def test_paper_viewer_js_api_fallback_in_node(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")
    js_path = REPO_ROOT / "web" / "assets" / "paper_viewer.js"
    harness = tmp_path / "harness.js"
    harness.write_text(
        """
const fs = require('fs');
const vm = require('vm');
const jsPath = process.argv[2];
const code = fs.readFileSync(jsPath, 'utf8');

function makeNode(tag) {
  return {
    tagName: tag.toUpperCase(),
    className: '',
    textContent: '',
    attrs: {},
    children: [],
    style: {},
    hidden: false,
    classList: { add() {}, remove() {} },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    appendChild(c) { this.children.push(c); return c; },
    removeChild(c) { this.children = this.children.filter(x => x !== c); },
    addEventListener() {},
    querySelector() { return null; },
    get firstChild() { return this.children[0] || null; },
  };
}
function collectText(n) {
  if (!n) return '';
  if (n.textContent && !n.children.length) return n.textContent;
  return (n.textContent || '') + n.children.map(collectText).join(' ');
}

const fetched = [];
const root = makeNode('div');
root.setAttribute('data-shards-base', '../papers/shards/');
root.setAttribute('data-api-base', '/api/paper');
root.setAttribute('data-map-href', '../map/index.html');
root.setAttribute('data-papers-href', '../papers/index.html');
root.setAttribute('data-site-url', 'https://example.org');

const sandbox = {
  URLSearchParams,
  TextEncoder,
  console,
  setTimeout: () => 0,
  navigator: {},
  window: {
    location: { search: '?id=PMC1000001', hash: '', protocol: 'https:' },
    setTimeout: () => 0,
    fetch: (url) => {
      fetched.push(url);
      if (url.indexOf('/papers/shards/') !== -1) {
        return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({}) });
      }
      if (url === '/api/paper/PMC1000001') {
        return Promise.resolve({
          ok: true,
          status: 200,
          json: () => Promise.resolve({
            paper_id: 'PMC1000001',
            pmcid: 'PMC1000001',
            title: 'Fallback API Title',
            year: 2025,
            journal: 'Open Bio',
            contributor_handle: 'user-01',
            retracted: false,
            nodes: {
              'gene:HGNC:11998': { node_id: 'gene:HGNC:11998', label: 'TP53' },
              'disease:MONDO:0005148': { node_id: 'disease:MONDO:0005148', label: 'diabetes' },
            },
            claims: [{
              claim_id: 'PMC1000001.c01',
              subject_id: 'gene:HGNC:11998',
              object_id: 'disease:MONDO:0005148',
              predicate: 'increases',
              predicate_label: 'increases',
              direction: 'increase',
              significance: 'significant',
              verification_status: 'reader_verified',
              locator_section: 'Results',
              locator_figure_or_table: 'Fig 2',
            }],
          }),
        });
      }
      return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({}) });
    },
  },
  document: {
    readyState: 'complete',
    title: '',
    head: makeNode('head'),
    body: makeNode('body'),
    createElement: makeNode,
    createTextNode: (t) => ({ textContent: String(t), children: [] }),
    querySelector: (sel) => (sel === '[data-paper-viewer]' ? root : null),
    addEventListener() {},
  },
};
sandbox.fetch = sandbox.window.fetch;
vm.runInNewContext(code, sandbox, { filename: 'paper_viewer.js' });
setTimeout(() => {
  process.stdout.write(JSON.stringify({ fetched, text: collectText(root) }));
}, 50);
""",
        encoding="utf-8",
    )
    proc = subprocess.run([node_bin, str(harness), str(js_path)], capture_output=True, text=True, check=True)
    out = json.loads(proc.stdout)
    assert len(out["fetched"]) >= 2
    assert "/papers/shards/" in out["fetched"][0]
    assert out["fetched"][1] == "/api/paper/PMC1000001"
    assert all(u == "/health" for u in out["fetched"][2:])
    assert "Fallback API Title" in out["text"]
    assert "TP53 increases diabetes" in out["text"]
