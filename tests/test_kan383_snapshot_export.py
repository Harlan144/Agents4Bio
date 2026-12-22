"""Tests for deterministic public snapshot export (KAN-383)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import tarfile

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "export_public_snapshot.py"


def _load_exporter():
    spec = importlib.util.spec_from_file_location("export_public_snapshot", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _create_fixture_db(db_path: Path, *, evidence_summary: str | None = None, add_quote_col: bool = False) -> None:
    conn = sqlite3.connect(db_path)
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
                link_key TEXT NOT NULL UNIQUE,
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
                dataset_ids_json TEXT,
                evidence_summary TEXT,
                verification_status TEXT NOT NULL,
                verification_status_label TEXT NOT NULL,
                locator_section TEXT,
                locator_figure_or_table TEXT,
                study_design TEXT
            );

            CREATE TABLE method_performance_claims (
                claim_id TEXT PRIMARY KEY,
                paper_id TEXT NOT NULL,
                method_label TEXT NOT NULL,
                method_version TEXT,
                comparator_label TEXT,
                comparator_version TEXT,
                comparison_outcome TEXT NOT NULL,
                task_label TEXT NOT NULL,
                target_entity_id TEXT,
                target_entity_label TEXT,
                assay_ref TEXT,
                significance TEXT NOT NULL,
                evaluation_split TEXT NOT NULL,
                context_id TEXT NOT NULL,
                dataset_count INTEGER,
                verification_status TEXT NOT NULL,
                verification_status_label TEXT NOT NULL
            );

            CREATE TABLE two_paper_edges (
                edge_key TEXT PRIMARY KEY,
                edge_kind TEXT NOT NULL,
                source_id TEXT NOT NULL,
                target_id TEXT NOT NULL,
                source_label TEXT NOT NULL,
                target_label TEXT NOT NULL,
                directed INTEGER NOT NULL,
                predicate_family TEXT NOT NULL,
                predicate_family_label TEXT NOT NULL,
                context_json TEXT NOT NULL,
                claim_count INTEGER NOT NULL,
                paper_count INTEGER NOT NULL,
                independent_paper_count INTEGER NOT NULL,
                paper_ids_json TEXT NOT NULL,
                papers_json TEXT NOT NULL,
                directions_json TEXT NOT NULL,
                directions_agree INTEGER NOT NULL,
                direction_status TEXT NOT NULL,
                direction_counts_json TEXT NOT NULL,
                independence_rule TEXT NOT NULL,
                shared_authors_json TEXT NOT NULL,
                recomputed_supported INTEGER NOT NULL,
                recomputed_status TEXT NOT NULL,
                recomputed_support_json TEXT NOT NULL
            );
            """
        )
        if add_quote_col:
            conn.execute("CREATE TABLE leaked_quotes (id INTEGER PRIMARY KEY, quote TEXT)")
        conn.execute(
            "INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("0.3", "2026-12-01T00:00:00Z", "abcdef1", 2, 2, 2, 1, 1, 1, 1, 0, "CC BY 4.0 (see LICENSE-DATA.md)"),
        )
        conn.executemany(
            "INSERT INTO papers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("PMC0000003", "Second paper", "Journal B", 2025, "10.1000/b", "2", "PMC0000003", "https://doi.org/10.1000/b", "0.4", "open_access_reuse", "CC BY 4.0", 0, "synth_contrib_b", "papers/PMC0000/PMC0000003", 1, "2026-12-01T00:00:00Z"),
                ("PMC0000002", "First paper", "Journal A", 2024, "10.1000/a", "1", "PMC0000002", "https://doi.org/10.1000/a", "0.4", "open_access_reuse", "CC BY 4.0", 0, "synth_contrib_a", "papers/PMC0000/PMC0000002", 1, "2026-11-30T00:00:00Z"),
            ],
        )
        conn.executemany(
            "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("gene:HGNC:2", "HGNC:2", "GENE_B", "gene", "Gene", "HGNC", "NCBITaxon:9606", 1, 2, 2, "HGNC", "gene"),
                ("gene:HGNC:1", "HGNC:1", "GENE_A", "gene", "Gene", "HGNC", "NCBITaxon:9606", 1, 2, 2, "HGNC", "gene"),
            ],
        )
        conn.execute(
            "INSERT INTO links VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (1, "lk:1", "gene:HGNC:1", "gene:HGNC:2", 1, "regulates", "Regulates", "edge", "increase", 1, '["increase"]', "distinct_authors", 2, 2, '["PMC0000002","PMC0000003"]', '{"taxon":"NCBITaxon:9606"}'),
        )
        conn.executemany(
            "INSERT INTO claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("PMC0000003.c1", "PMC0000003", "biological", "finding", "gene:HGNC:1", "activates", "Activates", "regulates", "increase", "Increase", "gene:HGNC:2", "p<0.01", "Significant", "lk:1", "NCBITaxon:9606", None, None, None, '{"taxon":"NCBITaxon:9606"}', None, evidence_summary, "unverified", "Unverified", "Results", "Fig 2", "perturbation"),
                ("PMC0000002.c1", "PMC0000002", "biological", "finding", "gene:HGNC:1", "activates", "Activates", "regulates", "increase", "Increase", "gene:HGNC:2", "p<0.05", "Significant", "lk:1", "NCBITaxon:9606", None, None, None, '{"taxon":"NCBITaxon:9606"}', '["GSE000001"]', None, "verified", "Verified", "Results", "Fig 1", "knockout"),
            ],
        )
        conn.execute(
            "INSERT INTO method_performance_claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("PMC0000002.m1", "PMC0000002", "MethodX", "1.0", "BaselineY", "1.0", "outperforms", "benchmark", "MONDO:0000001", "Disease", "EFO:0000001", "p<0.05", "held_out", "ctx1", 2, "verified", "Verified"),
        )
        conn.execute(
            "INSERT INTO two_paper_edges VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("tpe:1", "biological", "gene:HGNC:1", "gene:HGNC:2", "GENE_A", "GENE_B", 1, "regulates", "Regulates", '{}', 2, 2, 2, '["PMC0000002","PMC0000003"]', '[]', '["increase"]', 1, "agree", '{"increase":2}', "distinct_authors", '[]', 1, "supported", '{"supported":true}'),
        )
        conn.commit()
    finally:
        conn.close()


def _create_fixture_papers(papers_root: Path, count: int = 5) -> None:
    for idx in range(count):
        pmc = f"PMC100000{idx}"
        pdir = papers_root / "PMC1000" / pmc
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "paper.yaml").write_text(f"paper_id: {pmc}\ntitle: Paper {idx}\n", encoding="utf-8")
        (pdir / "claims.yaml").write_text("claims: []\n", encoding="utf-8")


def _create_license(path: Path) -> None:
    path.write_text("# Data License\nCC BY 4.0\n", encoding="utf-8")


def _collect_tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_deterministic_export_and_parity(tmp_path: Path) -> None:
    mod = _load_exporter()
    db_path = tmp_path / "a4b_map.sqlite"
    lic_path = tmp_path / "LICENSE-DATA.md"
    papers_root = tmp_path / "papers"
    _create_fixture_db(db_path)
    _create_license(lic_path)
    _create_fixture_papers(papers_root, count=5)

    out_a = tmp_path / "out_a"
    out_b = tmp_path / "out_b"
    summary_a = mod.export_public_snapshot(
        sqlite_path=db_path,
        license_file=lic_path,
        out_dir=out_a,
        papers_root=papers_root,
        shard_size=2,
        include_sqlite_gz=True,
    )
    mod.export_public_snapshot(
        sqlite_path=db_path,
        license_file=lic_path,
        out_dir=out_b,
        papers_root=papers_root,
        shard_size=2,
        include_sqlite_gz=True,
    )

    files_a = _collect_tree_bytes(out_a)
    files_b = _collect_tree_bytes(out_b)
    assert sorted(files_a) == sorted(files_b)
    for rel, content in files_a.items():
        assert content == files_b[rel], f"non-deterministic bytes in {rel}"

    # SHA256SUMS covers every listed data/doc file, excluding itself and snapshot_manifest.json.
    sums_lines = [ln for ln in (out_a / "SHA256SUMS").read_text(encoding="utf-8").splitlines() if ln]
    recorded = {}
    for ln in sums_lines:
        digest, rel = ln.split("  ", 1)
        recorded[rel] = digest
        assert _sha256(out_a / rel) == digest
    expected_rel = {rel for rel in files_a if rel not in {"SHA256SUMS", "snapshot_manifest.json"}}
    assert set(recorded) == expected_rel
    assert "snapshot_manifest.json" not in recorded
    assert "SHA256SUMS" not in recorded
    assert [ln.split("  ", 1)[1] for ln in sums_lines] == sorted(expected_rel)

    # Manifest matches schema, size_bytes entries, summary totals, and counts.
    manifest = json.loads((out_a / "snapshot_manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    assert manifest["build_commit"] == "abcdef1"
    assert manifest["built_at"] == "2026-12-01T00:00:00Z"
    assert [entry["path"] for entry in manifest["files"]] == sorted(expected_rel)
    for entry in manifest["files"]:
        assert "bytes" not in entry
        assert entry["size_bytes"] == len(files_a[entry["path"]])
        assert entry["sha256"] == recorded[entry["path"]]
    assert summary_a["file_count"] == len(manifest["files"]) == len(sums_lines)
    assert summary_a["total_bytes"] == sum(entry["size_bytes"] for entry in manifest["files"])
    assert manifest["counts"]["papers"] == 2
    assert manifest["counts"]["claims"] == 2
    assert manifest["counts"]["nodes"] == 2
    assert manifest["counts"]["links"] == 1
    assert manifest["counts"]["method_performance_claims"] == 1
    assert manifest["counts"]["two_paper_edges"] == 1
    assert manifest["counts"]["archive_shard_count"] == 3
    assert manifest["counts"]["archived_paper_count"] == 5

    # README YAML frontmatter is valid Hugging Face Datasets metadata and accurately describes archived quotes (B2).
    readme_text = (out_a / "README.md").read_text(encoding="utf-8")
    assert readme_text.startswith("---\n")
    assert "No paper quotes" not in readme_text
    assert "not relicensed under CC BY 4.0" in readme_text
    assert "<OWNER>/<DATASET_REPO>" in readme_text
    frontmatter = yaml.safe_load(readme_text.split("---\n", 2)[1])
    assert frontmatter["license"] == "cc-by-4.0"
    cfg_names = [c["config_name"] for c in frontmatter["configs"]]
    assert cfg_names == ["papers", "claims", "nodes", "links", "method_performance_claims", "two_paper_edges"]

    # Manifest records pyarrow version.
    assert manifest["pyarrow_version"] == pa.__version__

    # Parquet row-count & content round-trip parity.
    conn = sqlite3.connect(db_path)
    try:
        for tbl, order_col, _ in mod.EXPORT_TABLES:
            pq_table = pq.read_table(out_a / "data" / f"{tbl}.parquet")
            db_rows = conn.execute(f"SELECT * FROM {tbl} ORDER BY {order_col} ASC").fetchall()
            assert pq_table.num_rows == len(db_rows)
            pq_rows = [
                tuple(pq_table.column(c)[r].as_py() for c in range(pq_table.num_columns))
                for r in range(pq_table.num_rows)
            ]
            assert pq_rows == db_rows
    finally:
        conn.close()

    # Sharded tar.gz contains all 5 papers across 3 shards.
    shards = sorted((out_a / "archives").glob("papers_*.tar.gz"))
    assert [s.name for s in shards] == ["papers_0000.tar.gz", "papers_0001.tar.gz", "papers_0002.tar.gz"]
    seen_papers: list[str] = []
    for shard in shards:
        with tarfile.open(shard, "r:gz") as tf:
            for member in tf.getmembers():
                assert member.mtime == 0
                assert member.uid == 0 and member.gid == 0
                if member.name.endswith("/paper.yaml"):
                    seen_papers.append(member.name)
    assert len(seen_papers) == 5
    assert len(set(seen_papers)) == 5


def test_privacy_refusal_quote_column(tmp_path: Path) -> None:
    mod = _load_exporter()
    db_path = tmp_path / "a4b_map.sqlite"
    lic_path = tmp_path / "LICENSE-DATA.md"
    _create_fixture_db(db_path, add_quote_col=True)
    _create_license(lic_path)
    with pytest.raises(ValueError, match="quote"):
        mod.export_public_snapshot(sqlite_path=db_path, license_file=lic_path, out_dir=tmp_path / "out")


def test_privacy_refusal_evidence_summary(tmp_path: Path) -> None:
    mod = _load_exporter()
    db_path = tmp_path / "a4b_map.sqlite"
    lic_path = tmp_path / "LICENSE-DATA.md"
    _create_fixture_db(db_path, evidence_summary="non-empty summary")
    _create_license(lic_path)
    with pytest.raises(ValueError, match="evidence_summary"):
        mod.export_public_snapshot(sqlite_path=db_path, license_file=lic_path, out_dir=tmp_path / "out")


def test_symlink_refusals(tmp_path: Path) -> None:
    mod = _load_exporter()
    db_path = tmp_path / "a4b_map.sqlite"
    lic_path = tmp_path / "LICENSE-DATA.md"
    papers_root = tmp_path / "papers"
    _create_fixture_db(db_path)
    _create_license(lic_path)
    _create_fixture_papers(papers_root, count=2)

    db_link = tmp_path / "db_link.sqlite"
    db_link.symlink_to(db_path)
    with pytest.raises(ValueError, match="symlink"):
        mod.export_public_snapshot(sqlite_path=db_link, license_file=lic_path, out_dir=tmp_path / "out1")

    lic_link = tmp_path / "lic_link.md"
    lic_link.symlink_to(lic_path)
    with pytest.raises(ValueError, match="symlink"):
        mod.export_public_snapshot(sqlite_path=db_path, license_file=lic_link, out_dir=tmp_path / "out2")

    real_out = tmp_path / "real_out"
    real_out.mkdir()
    out_link = tmp_path / "out_link"
    out_link.symlink_to(real_out)
    with pytest.raises(ValueError, match="symlink"):
        mod.export_public_snapshot(sqlite_path=db_path, license_file=lic_path, out_dir=out_link)

    sneaky_link = papers_root / "PMC1000" / "PMC1000000" / "link.txt"
    sneaky_link.symlink_to(lic_path)
    with pytest.raises(ValueError, match="symlink"):
        mod.export_public_snapshot(
            sqlite_path=db_path,
            license_file=lic_path,
            out_dir=tmp_path / "out4",
            papers_root=papers_root,
        )


def test_empty_required_table_refused(tmp_path: Path) -> None:
    mod = _load_exporter()
    db_path = tmp_path / "a4b_map.sqlite"
    lic_path = tmp_path / "LICENSE-DATA.md"
    _create_fixture_db(db_path)
    _create_license(lic_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM claims")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="empty"):
        mod.export_public_snapshot(sqlite_path=db_path, license_file=lic_path, out_dir=tmp_path / "out")


def test_privacy_refusal_unlisted_columns_and_mixed_case_quote(tmp_path: Path) -> None:
    mod = _load_exporter()
    db_path = tmp_path / "a4b_map.sqlite"
    lic_path = tmp_path / "LICENSE-DATA.md"
    _create_fixture_db(db_path)
    _create_license(lic_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("ALTER TABLE claims ADD COLUMN quote_text TEXT")
        conn.execute("ALTER TABLE papers ADD COLUMN contributor_email TEXT")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="unlisted column"):
        mod.export_public_snapshot(sqlite_path=db_path, license_file=lic_path, out_dir=tmp_path / "out1")

    db_mixed = tmp_path / "mixed.sqlite"
    _create_fixture_db(db_mixed)
    conn = sqlite3.connect(db_mixed)
    try:
        conn.execute("CREATE TABLE extra_tbl (id INTEGER PRIMARY KEY, Quote TEXT)")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="quote"):
        mod.export_public_snapshot(sqlite_path=db_mixed, license_file=lic_path, out_dir=tmp_path / "out2")


def test_allowed_columns_matches_map_sqlite_schema() -> None:
    from a4b.map_sqlite import _create_schema

    mod = _load_exporter()
    conn = sqlite3.connect(":memory:")
    try:
        _create_schema(conn)
        for tbl, _, _ in mod.EXPORT_TABLES:
            cols = [str(row[1]) for row in conn.execute(f"PRAGMA table_info({tbl})").fetchall()]
            assert cols == list(mod.ALLOWED_COLUMNS[tbl]), f"column drift in {tbl}"
    finally:
        conn.close()


def test_missing_expected_column_refused(tmp_path: Path) -> None:
    mod = _load_exporter()
    db_path = tmp_path / "a4b_map.sqlite"
    lic_path = tmp_path / "LICENSE-DATA.md"
    _create_fixture_db(db_path)
    _create_license(lic_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("ALTER TABLE papers DROP COLUMN added_at")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="missing expected column"):
        mod.export_public_snapshot(sqlite_path=db_path, license_file=lic_path, out_dir=tmp_path / "out")


def test_archive_allowlist_and_refusals(tmp_path: Path) -> None:
    mod = _load_exporter()
    db_path = tmp_path / "a4b_map.sqlite"
    lic_path = tmp_path / "LICENSE-DATA.md"
    papers_root = tmp_path / "papers"
    _create_fixture_db(db_path)
    _create_license(lic_path)
    _create_fixture_papers(papers_root, count=1)

    pdir = next(papers_root.rglob("paper.yaml")).parent
    (pdir / "experiments.yaml").write_text("experiments: []\n", encoding="utf-8")
    (pdir / "links.yaml").write_text("links: []\n", encoding="utf-8")
    (pdir / "data.yaml").write_text("datasets: []\n", encoding="utf-8")
    for sub, fname in (
        ("reviews", "contrib-a.yaml"),
        ("reproductions", "contrib-a.yaml"),
        ("confirmations", "contrib-a.yaml"),
        ("blind_passes", "contrib-a.yaml"),
        ("sample_sheet_audits", "contrib-a.yaml"),
        ("sample_sheet_audits", "contrib-a.GSE000001.yaml"),
    ):
        d = pdir / sub
        d.mkdir(exist_ok=True)
        (d / fname).write_text("schema_version: 1\n", encoding="utf-8")
    (pdir / "reviews" / ".hidden.yaml").write_text("secret: true\n", encoding="utf-8")
    (pdir / ".env").write_text("TOKEN=synthetic\n", encoding="utf-8")
    (pdir / ".paper.yaml.swp").write_text("swap\n", encoding="utf-8")
    hidden_stage = papers_root / ".staging" / "PMC9999999"
    hidden_stage.mkdir(parents=True)
    (hidden_stage / "paper.yaml").write_text("paper_id: PMC9999999\n", encoding="utf-8")

    out = tmp_path / "out"
    summary = mod.export_public_snapshot(
        sqlite_path=db_path,
        license_file=lic_path,
        out_dir=out,
        papers_root=papers_root,
    )
    assert summary["counts"]["skipped_archive_file_count"] == 4

    names: list[str] = []
    for shard in sorted((out / "archives").glob("*.tar.gz")):
        with tarfile.open(shard, "r:gz") as tf:
            names.extend(tf.getnames())
    assert sorted(n.split("/", 3)[-1] for n in names) == [
        "blind_passes/contrib-a.yaml",
        "claims.yaml",
        "confirmations/contrib-a.yaml",
        "data.yaml",
        "experiments.yaml",
        "links.yaml",
        "paper.yaml",
        "reproductions/contrib-a.yaml",
        "reviews/contrib-a.yaml",
        "sample_sheet_audits/contrib-a.GSE000001.yaml",
        "sample_sheet_audits/contrib-a.yaml",
    ]

    # Unexpected non-hidden files fail loudly.
    (pdir / "draft_notes.txt").write_text("unmerged draft\n", encoding="utf-8")
    with pytest.raises(ValueError, match="non-allowlisted file"):
        mod.export_public_snapshot(
            sqlite_path=db_path,
            license_file=lic_path,
            out_dir=tmp_path / "out_bad_root",
            papers_root=papers_root,
        )
    (pdir / "draft_notes.txt").unlink()

    (pdir / "reviews" / "Bad_Name.yaml").write_text("review_id: x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="non-allowlisted file"):
        mod.export_public_snapshot(
            sqlite_path=db_path,
            license_file=lic_path,
            out_dir=tmp_path / "out_bad_review",
            papers_root=papers_root,
        )
    (pdir / "reviews" / "Bad_Name.yaml").unlink()

    extra_dir = pdir / "other_subdir"
    extra_dir.mkdir()
    (extra_dir / "note.yaml").write_text("x: 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="non-allowlisted file"):
        mod.export_public_snapshot(
            sqlite_path=db_path,
            license_file=lic_path,
            out_dir=tmp_path / "out_bad_subdir",
            papers_root=papers_root,
        )


def test_card_without_archives_and_with_archived_quotes(tmp_path: Path) -> None:
    mod = _load_exporter()
    db_path = tmp_path / "a4b_map.sqlite"
    lic_path = tmp_path / "LICENSE-DATA.md"
    papers_root = tmp_path / "papers"
    _create_fixture_db(db_path)
    _create_license(lic_path)
    _create_fixture_papers(papers_root, count=1)
    cl = next(papers_root.rglob("claims.yaml"))
    cl.write_text("claims:\n- claim_id: c1\n  quote: synthetic quote sentence\n", encoding="utf-8")

    out_no_arch = tmp_path / "out_no_arch"
    mod.export_public_snapshot(sqlite_path=db_path, license_file=lic_path, out_dir=out_no_arch)
    card_no_arch = (out_no_arch / "README.md").read_text(encoding="utf-8")
    assert "Structured Parquet tables contain no paper quotes" in card_no_arch
    assert "archives/papers_XXXX.tar.gz" not in card_no_arch

    out_with_arch = tmp_path / "out_with_arch"
    mod.export_public_snapshot(
        sqlite_path=db_path,
        license_file=lic_path,
        out_dir=out_with_arch,
        papers_root=papers_root,
    )
    card_with_arch = (out_with_arch / "README.md").read_text(encoding="utf-8")
    assert "No paper quotes" not in card_with_arch
    assert "`claims.yaml`, `experiments.yaml`, `reviews/*.yaml`" in card_with_arch
    assert "not relicensed under CC BY 4.0" in card_with_arch


def test_empty_optional_tables_succeed(tmp_path: Path) -> None:
    mod = _load_exporter()
    db_path = tmp_path / "a4b_map.sqlite"
    lic_path = tmp_path / "LICENSE-DATA.md"
    _create_fixture_db(db_path)
    _create_license(lic_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM method_performance_claims")
        conn.execute("DELETE FROM two_paper_edges")
        conn.commit()
    finally:
        conn.close()
    out = tmp_path / "out"
    mod.export_public_snapshot(sqlite_path=db_path, license_file=lic_path, out_dir=out)
    assert pq.read_table(out / "data" / "method_performance_claims.parquet").num_rows == 0
    assert pq.read_table(out / "data" / "two_paper_edges.parquet").num_rows == 0


def test_build_commit_override_and_validation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _load_exporter()
    db_path = tmp_path / "a4b_map.sqlite"
    lic_path = tmp_path / "LICENSE-DATA.md"
    _create_fixture_db(db_path)
    _create_license(lic_path)

    full_sha = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
    out_cli = tmp_path / "out_cli"
    rc = mod.main(
        [
            "--sqlite",
            str(db_path),
            "--license-file",
            str(lic_path),
            "--out-dir",
            str(out_cli),
            "--build-commit",
            full_sha,
        ]
    )
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    manifest = json.loads((out_cli / "snapshot_manifest.json").read_text(encoding="utf-8"))
    readme = (out_cli / "README.md").read_text(encoding="utf-8")
    assert summary["build_commit"] == full_sha
    assert manifest["build_commit"] == full_sha
    assert f"`{full_sha}`" in readme

    for bad_commit in ("", "abc123", "a" * 41, "ABCDEF1", "abcdefg"):
        with pytest.raises(ValueError, match="build-commit"):
            mod.export_public_snapshot(
                sqlite_path=db_path,
                license_file=lic_path,
                out_dir=tmp_path / "out_bad",
                build_commit=bad_commit,
            )

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE meta SET build_commit = ?", ("abc123",))
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match=r"meta\.build_commit"):
        mod.export_public_snapshot(
            sqlite_path=db_path,
            license_file=lic_path,
            out_dir=tmp_path / "out_bad_meta",
        )
    out_override = tmp_path / "out_override"
    res = mod.export_public_snapshot(
        sqlite_path=db_path,
        license_file=lic_path,
        out_dir=out_override,
        build_commit="1a46cda",
    )
    assert res["build_commit"] == "1a46cda"
