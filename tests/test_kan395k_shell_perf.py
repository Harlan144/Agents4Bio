"""Tests for indexed thin-shell summary queries in shell_pages._load_map_summary."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.server import shell_pages  # noqa: E402

_LEGACY_RECENT_SQL = (
    "SELECT paper_id, title, journal, year, contributor_handle, claim_count, added_at, retracted "
    "FROM papers "
    "ORDER BY (added_at IS NULL) ASC, added_at DESC, paper_id ASC "
    "LIMIT ?"
)

_RECENT_NON_NULL_SQL = (
    "SELECT paper_id, title, journal, year, contributor_handle, claim_count, added_at, retracted "
    "FROM papers "
    "WHERE added_at IS NOT NULL "
    "ORDER BY added_at DESC, paper_id ASC "
    "LIMIT ?"
)

_RECENT_NULL_SQL = (
    "SELECT paper_id, title, journal, year, contributor_handle, claim_count, added_at, retracted "
    "FROM papers "
    "WHERE added_at IS NULL "
    "ORDER BY paper_id ASC "
    "LIMIT ?"
)

_CONTRIB_STATS_SQL = (
    "SELECT contributor_handle, paper_count, claim_count "
    "FROM _contributor_stats "
    "ORDER BY paper_count DESC, claim_count DESC, contributor_handle ASC "
    "LIMIT ?"
)


def _create_map_db(
    db_path: Path,
    paper_rows: list[tuple[str, str, str | None, int | None, str | None, int, str | None, int]],
    *,
    with_contrib_stats: bool = False,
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
                tissue TEXT,
                cell_type TEXT,
                experimental_json TEXT,
                metrics_json TEXT,
                verification_status TEXT NOT NULL,
                verification_label TEXT NOT NULL,
                location_section TEXT,
                location_figure TEXT,
                evidence_type TEXT
            );
            CREATE INDEX idx_papers_added_at ON papers(added_at DESC, paper_id ASC);
            """
        )
        full_rows = [
            (
                pid,
                title,
                journal,
                year,
                None,
                None,
                None,
                None,
                "0.4",
                "open_access_reuse",
                "CC BY 4.0",
                retracted,
                handle,
                f"papers/00/{pid}",
                claim_count,
                added_at,
            )
            for pid, title, journal, year, handle, claim_count, added_at, retracted in paper_rows
        ]
        conn.executemany(
            "INSERT INTO papers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            full_rows,
        )
        total_claims = sum(r[5] for r in paper_rows)
        conn.execute(
            "INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "1",
                "2026-12-01T00:00:00Z",
                "abc1234",
                len(paper_rows),
                total_claims,
                0,
                0,
                0,
                0,
                0,
                0,
                "CC BY 4.0",
            ),
        )
        if with_contrib_stats:
            conn.executescript(
                """
                CREATE TABLE _contributor_stats (
                    contributor_handle TEXT PRIMARY KEY,
                    paper_count INTEGER NOT NULL,
                    claim_count INTEGER NOT NULL
                );
                CREATE INDEX idx_contrib_stats_rank
                    ON _contributor_stats(paper_count DESC, claim_count DESC, contributor_handle ASC);
                INSERT INTO _contributor_stats (contributor_handle, paper_count, claim_count)
                SELECT contributor_handle, COUNT(*), COALESCE(SUM(claim_count), 0)
                FROM papers
                WHERE contributor_handle IS NOT NULL AND TRIM(contributor_handle) != ''
                GROUP BY contributor_handle;
                """
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


def _legacy_recent_expected(db_path: Path) -> list[dict[str, object]]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(_LEGACY_RECENT_SQL, (shell_pages._RECENT_PAPERS_LIMIT,)).fetchall()
        return [
            {
                "paper_id": str(r["paper_id"]),
                "title": str(r["title"]),
                "journal": str(r["journal"]) if r["journal"] is not None else "",
                "year": int(r["year"]) if r["year"] is not None else None,
                "contributor_handle": (
                    str(r["contributor_handle"]) if r["contributor_handle"] is not None else ""
                ),
                "claim_count": int(r["claim_count"]),
                "added_at": str(r["added_at"]) if r["added_at"] is not None else "",
                "retracted": bool(r["retracted"]),
            }
            for r in rows
        ]
    finally:
        conn.close()


def _explain_details(conn: sqlite3.Connection, sql: str, params: tuple[object, ...]) -> list[str]:
    rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
    return [str(r[-1]) for r in rows]


@pytest.mark.parametrize("case", ["full_non_null", "mixed_backfill", "all_null"])
def test_recent_papers_parity_with_nulls_and_ties(tmp_path: Path, case: str) -> None:
    rows: list[tuple[str, str, str | None, int | None, str | None, int, str | None, int]] = []
    if case == "full_non_null":
        for i in range(30):
            ts = f"2026-01-{(i % 6) + 1:02d}T12:00:00Z"
            rows.append((f"PMC{2000000 - i:07d}", f"Title {i}", "J", 2026, "alice", i, ts, i % 2))
        rows.append(("PMC1000001", "Empty ts", "J", 2026, "alice", 1, "", 0))
        rows.append(("PMC1000000", "Null ts", "J", 2026, "alice", 1, None, 0))
    elif case == "mixed_backfill":
        for i in range(10):
            ts = f"2026-02-{(i % 3) + 1:02d}T00:00:00Z"
            rows.append((f"PMC{3000020 - i:07d}", f"NonNull {i}", "J", 2025, "bob", 2, ts, 0))
        rows.append(("PMC3000099", "Empty ts", None, None, None, 0, "", 0))
        for pid in [f"PMC40000{i:02d}" for i in range(30, 0, -1)]:
            rows.append((pid, f"Null {pid}", "J", 2024, "carol", 1, None, 0))
    else:
        for pid in ["PMC900005", "PMC900001", "PMC900003", "PMC900002", "PMC900004"]:
            rows.append((pid, f"Null {pid}", "J", 2024, "dave", 3, None, 0))

    db_path = _create_map_db(tmp_path / f"{case}.sqlite", rows)
    summary = shell_pages._load_map_summary(db_path)
    expected = _legacy_recent_expected(db_path)

    assert summary["recent_papers"] == expected
    if case == "full_non_null":
        assert len(expected) == shell_pages._RECENT_PAPERS_LIMIT
        assert all(p["added_at"] != "" for p in expected)
    elif case == "mixed_backfill":
        assert len(expected) == shell_pages._RECENT_PAPERS_LIMIT
        non_null_tail = [p for p in expected if p["added_at"] != ""]
        null_tail = [p for p in expected if p["added_at"] == ""]
        assert len(non_null_tail) == 10
        assert len(null_tail) == 15
        # First empty-string added_at is non-null, followed by NULL rows sorted by paper_id ASC.
        assert null_tail[0]["paper_id"] == "PMC3000099"
        assert [p["paper_id"] for p in null_tail[1:]] == [
            f"PMC40000{i:02d}" for i in range(1, 15)
        ]
    else:
        assert [p["paper_id"] for p in expected] == [
            "PMC900001",
            "PMC900002",
            "PMC900003",
            "PMC900004",
            "PMC900005",
        ]


def test_recent_papers_skips_null_query_when_limit_filled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        (f"PMC{1000000 + i}", f"T{i}", "J", 2026, "u1", 1, f"2026-03-{(i % 20) + 1:02d}T00:00:00Z", 0)
        for i in range(shell_pages._RECENT_PAPERS_LIMIT + 5)
    ]
    rows.append(("PMC9999999", "Null", "J", 2026, "u1", 1, None, 0))
    db_path = _create_map_db(tmp_path / "full.sqlite", rows)

    seen_sql: list[str] = []
    real_open = shell_pages.open_ro_immutable

    def _tracing_open(path: Path) -> sqlite3.Connection:
        conn = real_open(path)
        conn.set_trace_callback(seen_sql.append)
        return conn

    monkeypatch.setattr(shell_pages, "open_ro_immutable", _tracing_open)
    summary = shell_pages._load_map_summary(db_path)

    assert len(summary["recent_papers"]) == shell_pages._RECENT_PAPERS_LIMIT
    assert any("WHERE added_at IS NOT NULL" in s for s in seen_sql)
    assert not any("WHERE added_at IS NULL" in s for s in seen_sql)


def test_top_contributors_parity_with_and_without_stats_table(tmp_path: Path) -> None:
    rows: list[tuple[str, str, str | None, int | None, str | None, int, str | None, int]] = []
    pid_num = 1000000
    # 58 distinct contributors with ties on paper_count, claim_count, and handle ordering.
    for idx in range(58):
        handle = f"contrib-{idx:02d}"
        paper_count = 3 if idx < 10 else (2 if idx < 30 else 1)
        claim_per_paper = (idx % 4) + 1
        for _ in range(paper_count):
            pid_num += 1
            rows.append(
                (f"PMC{pid_num}", f"Paper {pid_num}", "J", 2026, handle, claim_per_paper, "2026-01-01T00:00:00Z", 0)
            )
    # Ignored null, empty, and whitespace-only handles.
    for bad_handle in (None, "", "   "):
        pid_num += 1
        rows.append((f"PMC{pid_num}", "Ignored", "J", 2026, bad_handle, 99, "2026-01-01T00:00:00Z", 0))

    legacy_db = _create_map_db(tmp_path / "legacy.sqlite", rows, with_contrib_stats=False)
    stats_db = _create_map_db(tmp_path / "stats.sqlite", rows, with_contrib_stats=True)

    legacy_summary = shell_pages._load_map_summary(legacy_db)
    stats_summary = shell_pages._load_map_summary(stats_db)

    assert stats_summary["top_contributors"] == legacy_summary["top_contributors"]
    assert len(stats_summary["top_contributors"]) == shell_pages._TOP_CONTRIBUTORS_LIMIT
    assert stats_summary["counts"]["contributors"] == 58
    assert legacy_summary["counts"]["contributors"] == 58

    # Confirm _contributor_stats is authoritative when present (even when empty).
    empty_stats_db = _create_map_db(tmp_path / "empty_stats.sqlite", rows[:3], with_contrib_stats=True)
    conn = sqlite3.connect(str(empty_stats_db))
    try:
        conn.execute("DELETE FROM _contributor_stats")
        conn.commit()
    finally:
        conn.close()
    empty_summary = shell_pages._load_map_summary(empty_stats_db)
    assert empty_summary["top_contributors"] == []
    assert empty_summary["counts"]["contributors"] == 0


def test_explain_query_plan_uses_indexes(tmp_path: Path) -> None:
    rows = [
        (f"PMC{1000000 + i}", f"Title {i}", "J", 2026, f"u{i % 10}", i % 5, f"2026-01-{(i % 28) + 1:02d}T00:00:00Z", 0)
        for i in range(120)
    ]
    rows.extend(
        [(f"PMC20000{i:02d}", f"Null {i}", "J", 2025, f"u{i % 10}", 1, None, 0) for i in range(10)]
    )
    db_path = _create_map_db(tmp_path / "plan.sqlite", rows, with_contrib_stats=True)

    conn = sqlite3.connect(str(db_path))
    try:
        non_null_plan = _explain_details(
            conn, _RECENT_NON_NULL_SQL, (shell_pages._RECENT_PAPERS_LIMIT,)
        )
        non_null_text = " | ".join(non_null_plan)
        assert "idx_papers_added_at" in non_null_text, non_null_text
        assert "SCAN papers" not in non_null_text, non_null_text
        assert "TEMP B-TREE" not in non_null_text, non_null_text

        null_plan = _explain_details(
            conn, _RECENT_NULL_SQL, (shell_pages._RECENT_PAPERS_LIMIT,)
        )
        null_text = " | ".join(null_plan)
        assert "idx_papers_added_at" in null_text, null_text
        assert "SCAN papers" not in null_text, null_text
        assert "TEMP B-TREE" not in null_text, null_text

        contrib_plan = _explain_details(
            conn, _CONTRIB_STATS_SQL, (shell_pages._TOP_CONTRIBUTORS_LIMIT,)
        )
        contrib_text = " | ".join(contrib_plan)
        assert "USING COVERING INDEX idx_contrib_stats_rank" in contrib_text, contrib_text
        assert "TEMP B-TREE" not in contrib_text, contrib_text
    finally:
        conn.close()
