"""Tests for IncrementalReviewsStore (KAN-395 Pillar 2B)."""

from __future__ import annotations

from a4b._sqlite import sqlite3

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from a4b.incremental_reviews_store import (
    SCHEMA_VERSION,
    IncrementalReviewsStore,
    QuestDefinition,
    ReviewFilingRecord,
    ReviewRecord,
    ReviewsStoreError,
    VerificationRecord,
    make_reviewer_key,
)
from a4b.quests import _evaluate_quests
from a4b.verification import collect_current_claim_verdicts, derive_claim_verification_status


def _rebuild_from_state(
    db_path: Path,
    reviews: dict[tuple[str, str, str], ReviewRecord],
    filings: dict[tuple[str, str], ReviewFilingRecord],
    verifications: dict[tuple[str, str], VerificationRecord],
    entered: set[str],
    quests: dict[str, QuestDefinition],
) -> dict[str, list[tuple]]:
    with IncrementalReviewsStore(db_path) as fresh:
        fresh.apply_batch(
            review_upserts=list(reviews.values()),
            verification_upserts=list(verifications.values()),
            quest_defs=list(quests.values()),
            review_filings=list(filings.values()),
            entered_papers=sorted(entered),
        )
        return fresh.snapshot()


def test_incremental_sequence_matches_fresh_rebuild(tmp_path: Path) -> None:
    inc_path = tmp_path / "inc.db"
    reviews_state: dict[tuple[str, str, str], ReviewRecord] = {}
    filings_state: dict[tuple[str, str], ReviewFilingRecord] = {}
    ver_state: dict[tuple[str, str], VerificationRecord] = {}
    entered_state: set[str] = set()
    quest_state: dict[str, QuestDefinition] = {}

    def apply_and_check(
        *,
        step: str,
        review_upserts: list[ReviewRecord] = (),
        review_deletes: list[tuple[str, str, str]] = (),
        verification_upserts: list[VerificationRecord] = (),
        verification_deletes: list[tuple[str, str]] = (),
        quest_defs: list[QuestDefinition] | None = None,
        review_filings: list[ReviewFilingRecord] = (),
        review_filing_deletes: list[tuple[str, str]] = (),
        entered_papers: list[str] = (),
        removed_papers: list[str] = (),
    ):
        res = store.apply_batch(
            review_upserts,
            review_deletes,
            verification_upserts,
            verification_deletes,
            quest_defs=quest_defs,
            review_filings=review_filings,
            review_filing_deletes=review_filing_deletes,
            entered_papers=entered_papers,
            removed_papers=removed_papers,
        )
        for rk in review_deletes:
            pid, cid, key = rk
            norm_k = key if key.startswith("id:") else key.casefold()
            reviews_state.pop((pid, cid, norm_k), None)
        for r in review_upserts:
            reviews_state[(r.paper_id, r.claim_id, make_reviewer_key(r.reviewer, r.reviewer_id))] = r
        for fk in review_filing_deletes:
            pid, key = fk
            norm_k = key if key.startswith("id:") else key.casefold()
            filings_state.pop((pid, norm_k), None)
        for f in review_filings:
            filings_state[(f.paper_id, make_reviewer_key(f.reviewer, f.reviewer_id))] = f
        for vk in verification_deletes:
            ver_state.pop(vk, None)
        for v in verification_upserts:
            ver_state[(v.paper_id, v.claim_id)] = v
        entered_state.difference_update(removed_papers)
        entered_state.update(entered_papers)
        if quest_defs is not None:
            for q in quest_defs:
                quest_state[q.quest_id] = q
        expected = _rebuild_from_state(
            tmp_path / f"fresh_{step}.db",
            reviews_state,
            filings_state,
            ver_state,
            entered_state,
            quest_state,
        )
        assert store.snapshot() == expected, f"mismatch after step {step}"
        return res

    with IncrementalReviewsStore(inc_path) as store:
        q1 = QuestDefinition(quest_id="q-alpha", paper_ids=("PMC1001", "PMC1002"), goal_count=2)
        q2 = QuestDefinition(quest_id="q-beta", paper_ids=("PMC1002", "PMC1003"), goal_count=1)
        r1 = apply_and_check(
            step="1_seed",
            review_upserts=[
                ReviewRecord(
                    "PMC1001", "c01", "Alice", "agrees", reviewer_id=101,
                    data_supports="yes", caught_plant=True, is_current=True,
                ),
                ReviewRecord(
                    "PMC1001", "c01", "Bob", "different_form", reviewer_id=102,
                    overclaim=False, data_supports="unclear", caught_plant=True, is_current=True,
                ),
                ReviewRecord(
                    "PMC1002", "c01", "Alice", "agrees", reviewer_id=101,
                    caught_plant=True, is_current=True,
                ),
            ],
            verification_upserts=[
                VerificationRecord("PMC1001", "c01", status="machine_verified", claims_content_sha256="a" * 64),
                VerificationRecord("PMC1002", "c01", status="machine_verified"),
                VerificationRecord("PMC1003", "c01", status="unverified"),
            ],
            quest_defs=[q1, q2],
        )
        assert r1.disagreement_delta == 0
        assert store.get_quest_progress("q-alpha")["is_complete"] is True
        assert store.get_quest_progress("q-beta")["completed_papers"] == 1
        assert store.get_quest_progress("q-beta")["entered_papers"] == 2
        assert store.get_quest_progress("q-beta")["is_complete"] is True
        assert store.get_paper_summary("PMC1001")["verifications"][0]["effective_status"] == "reader_verified"

        r2 = apply_and_check(
            step="2_conflict",
            review_upserts=[
                ReviewRecord(
                    "PMC1001", "c01", "Carol", "conflicts", reviewer_id=103,
                    data_supports="no", caught_plant=True, is_current=True,
                ),
                ReviewRecord(
                    "PMC1002", "c02", "Bob", "cannot_check", reviewer_id=102,
                    caught_plant=True, is_current=True,
                ),
            ],
        )
        assert r2.disagreement_delta == 1
        assert store.disagreed_claims() == [("PMC1001", "c01")]
        p1 = store.get_paper_summary("PMC1001")
        assert p1["disagreements"][0]["reviews_differ"] is True
        assert p1["disagreements"][0]["high_conflict_differ"] is True
        assert p1["disagreements"][0]["data_checked_count"] == 2
        assert p1["disagreements"][0]["data_unsupported_count"] == 1
        assert p1["verifications"][0]["effective_status"] == "disputed"
        p2 = store.get_paper_summary("PMC1002")
        assert [d for d in p2["disagreements"] if d["claim_id"] == "c02"][0]["cannot_check_count"] == 1
        # Quest progress follows main's entered-paper semantics (dispute/disagreement does not un-enter).
        assert store.get_quest_progress("q-alpha")["completed_papers"] == 2
        assert store.get_quest_progress("q-alpha")["is_complete"] is True

        r3 = apply_and_check(
            step="3_edit_flip",
            review_upserts=[
                ReviewRecord(
                    "PMC1001", "c01", "Carol", "agrees", reviewer_id=103,
                    data_supports="yes", caught_plant=True, is_current=True,
                ),
            ],
        )
        assert r3.disagreement_delta == -1
        assert store.disagreed_claims() == []
        assert store.get_paper_summary("PMC1001")["verifications"][0]["effective_status"] == "reader_verified"

        r4 = apply_and_check(
            step="4a_conflict_again",
            review_upserts=[
                ReviewRecord(
                    "PMC1001", "c01", "Carol", "conflicts", reviewer_id=103,
                    caught_plant=True, is_current=True,
                ),
            ],
        )
        assert r4.disagreement_delta == 1
        r5 = apply_and_check(
            step="4b_delete_carol",
            review_deletes=[("PMC1001", "c01", "id:103")],
        )
        assert r5.disagreement_delta == -1
        assert r5.reviews_deleted == 1
        assert store.get_reviewer_stats("id:103") is None
        assert "carol" not in store.get_review_tally()

        # Deleting verification removes entered state for PMC1003; explicit entered_papers keeps a paper entered.
        apply_and_check(
            step="5_ver_delete_and_entered",
            verification_deletes=[("PMC1003", "c01")],
            entered_papers=["PMC1004"],
        )
        assert store.get_quest_progress("q-beta")["entered_papers"] == 1
        assert store.get_quest_progress("q-beta")["completed_papers"] == 1
        assert store.get_quest_progress("q-beta")["is_complete"] is True

        apply_and_check(
            step="6_remove_verification_drops_quest",
            verification_deletes=[("PMC1002", "c01")],
            quest_defs=[QuestDefinition("q-alpha", ("PMC1001", "PMC1002"), goal_count=2)],
        )
        assert store.get_quest_progress("q-alpha")["completed_papers"] == 1
        assert store.get_quest_progress("q-alpha")["is_complete"] is False
        assert store.get_quest_progress("q-beta")["completed_papers"] == 0
        assert store.get_quest_progress("q-beta")["is_complete"] is False

        # Verify journal_mode is WAL and no quote/evidence_summary columns exist.
        mode = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"
        for (tbl,) in store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall():
            cols = {row[1] for row in store._conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
            assert "quote" not in cols
            assert "evidence_summary" not in cols


def test_b1_stale_dispute_cleared_by_later_rereview(tmp_path: Path) -> None:
    def acc(rid: int, verdict: str, current: bool, rank: int | None):
        return SimpleNamespace(
            doc={
                "paper_id": "PMC1",
                "verdicts": [{"claim_id": "c1", "verdict": verdict}],
                "provenance": {"reviewer": f"r{rid}", "reviewer_id": rid},
            },
            paper_dir=Path("PMC1"),
            real_ids={"c1"},
            current=current,
            caught_plant=True,
            unchanged_ids=frozenset(),
            unchanged_with_deps_ids=frozenset(),
            experiments_current=True,
            filing_rank=rank,
            dispute_rank=rank,
        )

    # Case 1: unranked stale dispute cleared by current plant-catching support (probe 04).
    v = collect_current_claim_verdicts([acc(1, "conflicts", False, None), acc(2, "agrees", True, None)])
    main_unranked = derive_claim_verification_status(
        machine_verified=False, verdicts=v.get("PMC1", {}).get("PMC1.c1", [])
    )
    with IncrementalReviewsStore(tmp_path / "b1_unranked.db") as s:
        s.apply_batch(
            review_upserts=[
                ReviewRecord(
                    "PMC1", "c1", "r1", "conflicts", reviewer_id=1, claims_key="content:old",
                    caught_plant=True, is_current=False,
                ),
                ReviewRecord(
                    "PMC1", "c1", "r2", "agrees", reviewer_id=2, claims_key="content:new",
                    caught_plant=True, is_current=True,
                ),
            ],
            verification_upserts=[VerificationRecord("PMC1", "c1")],
        )
        assert s.get_paper_summary("PMC1")["verifications"][0]["effective_status"] == main_unranked == "reader_verified"
        assert s.disagreed_claims() == []

    # Case 2: ranked stale dispute (rank 1) cleared by later support (rank 2).
    v2 = collect_current_claim_verdicts([acc(1, "conflicts", False, 1), acc(2, "agrees", True, 2)])
    main_later = derive_claim_verification_status(
        machine_verified=False, verdicts=v2.get("PMC1", {}).get("PMC1.c1", [])
    )
    with IncrementalReviewsStore(tmp_path / "b1_ranked_later.db") as s:
        s.apply_batch(
            review_upserts=[
                ReviewRecord(
                    "PMC1", "c1", "r1", "conflicts", reviewer_id=1, claims_key="content:old",
                    caught_plant=True, is_current=False, filing_rank=1, dispute_rank=1,
                ),
                ReviewRecord(
                    "PMC1", "c1", "r2", "agrees", reviewer_id=2, claims_key="content:new",
                    caught_plant=True, is_current=True, filing_rank=2, dispute_rank=2,
                ),
            ],
            verification_upserts=[VerificationRecord("PMC1", "c1")],
        )
        assert s.get_paper_summary("PMC1")["verifications"][0]["effective_status"] == main_later == "reader_verified"

    # Case 3: ranked stale dispute (rank 2) NOT cleared by earlier support (rank 1) or unranked support.
    with IncrementalReviewsStore(tmp_path / "b1_ranked_earlier.db") as s:
        s.apply_batch(
            review_upserts=[
                ReviewRecord(
                    "PMC1", "c1", "r1", "conflicts", reviewer_id=1, claims_key="content:old",
                    caught_plant=True, is_current=False, filing_rank=2, dispute_rank=2,
                ),
                ReviewRecord(
                    "PMC1", "c1", "r2", "agrees", reviewer_id=2, claims_key="content:new",
                    caught_plant=True, is_current=True, filing_rank=1, dispute_rank=1,
                ),
            ],
            verification_upserts=[VerificationRecord("PMC1", "c1")],
        )
        assert s.get_paper_summary("PMC1")["verifications"][0]["effective_status"] == "disputed"

    with IncrementalReviewsStore(tmp_path / "b1_ranked_vs_unranked.db") as s:
        s.apply_batch(
            review_upserts=[
                ReviewRecord(
                    "PMC1", "c1", "r1", "conflicts", reviewer_id=1, claims_key="content:old",
                    caught_plant=True, is_current=False, filing_rank=1, dispute_rank=1,
                ),
                ReviewRecord(
                    "PMC1", "c1", "r2", "agrees", reviewer_id=2, claims_key="content:new",
                    caught_plant=True, is_current=True,
                ),
            ],
            verification_upserts=[VerificationRecord("PMC1", "c1")],
        )
        assert s.get_paper_summary("PMC1")["verifications"][0]["effective_status"] == "disputed"

    # Case 4: unranked stale dispute NOT cleared by missed-plant support.
    with IncrementalReviewsStore(tmp_path / "b1_missed.db") as s:
        s.apply_batch(
            review_upserts=[
                ReviewRecord(
                    "PMC1", "c1", "r1", "conflicts", reviewer_id=1, claims_key="content:old",
                    caught_plant=True, is_current=False,
                ),
                ReviewRecord(
                    "PMC1", "c1", "r2", "agrees", reviewer_id=2, claims_key="content:new",
                    caught_plant=False, is_current=True,
                ),
            ],
            verification_upserts=[VerificationRecord("PMC1", "c1")],
        )
        assert s.get_paper_summary("PMC1")["verifications"][0]["effective_status"] == "disputed"


def test_b2_plant_gate_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        ReviewRecord("PMC1", "c1", "r", "agrees", reviewer_id=5)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        ReviewRecord("PMC1", "c1", "r", "agrees", reviewer_id=5, caught_plant=True)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        ReviewRecord("PMC1", "c1", "r", "agrees", reviewer_id=5, is_current=True)  # type: ignore[call-arg]

    with IncrementalReviewsStore(tmp_path / "b2.db") as s:
        with pytest.raises(ReviewsStoreError, match="caught_plant"):
            s.apply_batch(
                review_upserts=[
                    {"paper_id": "PMC1", "claim_id": "c1", "reviewer": "r", "reviewer_id": 5, "verdict": "agrees"}
                ],
                verification_upserts=[VerificationRecord("PMC1", "c1")],
            )
        with pytest.raises(ReviewsStoreError, match="is_current"):
            s.apply_batch(
                review_upserts=[
                    {
                        "paper_id": "PMC1", "claim_id": "c1", "reviewer": "r", "reviewer_id": 5,
                        "verdict": "agrees", "caught_plant": True,
                    }
                ],
            )
        for bad_base in ("reader_verified", "disputed", "gold"):
            with pytest.raises(ReviewsStoreError, match="base verification status"):
                s.apply_batch(verification_upserts=[VerificationRecord("PMC1", "c1", status=bad_base)])
        with pytest.raises(ReviewsStoreError, match="inconsistent verification base status"):
            s.apply_batch(
                verification_upserts=[VerificationRecord("PMC1", "c1", status="machine_verified", machine_verified=False)]
            )
        assert s.stats()["paper_reviews"] == 0
        assert s.stats()["paper_verifications"] == 0


def test_b3_review_tally_per_file_and_no_plant_papers(tmp_path: Path) -> None:
    # Probe 05: one review of 3 claims -> reviews=1, planted=1, caught=1 (while total_reviews=3).
    with IncrementalReviewsStore(tmp_path / "b3_derived.db") as s:
        s.apply_batch(
            review_upserts=[
                ReviewRecord("PMC1", f"c{i}", "r", "agrees", reviewer_id=7, caught_plant=True, is_current=True)
                for i in range(3)
            ]
        )
        st = s.get_reviewer_stats("id:7")
        assert st["reviews"] == 1
        assert st["planted"] == 1
        assert st["caught"] == 1
        assert st["total_reviews"] == 3
        assert st["caught_plant_count"] == 3
        assert s.get_review_tally() == {"r": {"login": "r", "reviews": 1, "planted": 1, "caught": 1}}

    # Explicit filings handle no-plant papers (earns=True, planted=0, caught=0) without granting reader_verified.
    with IncrementalReviewsStore(tmp_path / "b3_explicit.db") as s1, IncrementalReviewsStore(tmp_path / "b3_rev.db") as s2:
        revs = [
            ReviewRecord("PMC1", "c1", "Alice", "agrees", reviewer_id=10, caught_plant=False, is_current=True),
            ReviewRecord("PMC2", "c1", "Alice", "agrees", reviewer_id=10, caught_plant=True, is_current=True),
            ReviewRecord("PMC3", "c1", "Alice", "agrees", reviewer_id=10, caught_plant=False, is_current=True),
        ]
        filings = [
            ReviewFilingRecord("PMC1", "Alice", has_plant=False, caught=False, earns=True, reviewer_id=10),
            ReviewFilingRecord("PMC2", "Alice", has_plant=True, caught=True, earns=True, reviewer_id=10),
            ReviewFilingRecord("PMC3", "Alice", has_plant=True, caught=False, earns=False, reviewer_id=10),
        ]
        vers = [VerificationRecord("PMC1", "c1", status="machine_verified")]
        s1.apply_batch(review_upserts=revs, review_filings=filings, verification_upserts=vers)
        s2.apply_batch(review_filings=filings)
        s2.apply_batch(review_upserts=revs, verification_upserts=vers)
        assert s1.snapshot() == s2.snapshot()
        assert s1.get_review_tally() == {"alice": {"login": "Alice", "reviews": 2, "planted": 2, "caught": 1}}
        assert s1.get_paper_summary("PMC1")["verifications"][0]["effective_status"] == "machine_verified"

        # Invalid filing combinations refused.
        with pytest.raises(ReviewsStoreError, match="has_plant=False"):
            s1.apply_batch(
                review_filings=[
                    ReviewFilingRecord("PMC9", "Alice", has_plant=False, caught=True, earns=True, reviewer_id=10)
                ]
            )
        with pytest.raises(ReviewsStoreError, match="missed plant"):
            s1.apply_batch(
                review_filings=[
                    ReviewFilingRecord("PMC9", "Alice", has_plant=True, caught=False, earns=True, reviewer_id=10)
                ]
            )

        # Deleting filings and reviews cleans up rows completely.
        s1.apply_batch(
            review_deletes=[("PMC1", "c1", "id:10"), ("PMC2", "c1", "id:10"), ("PMC3", "c1", "id:10")],
            review_filing_deletes=[("PMC1", "id:10"), ("PMC2", "id:10"), ("PMC3", "id:10")],
        )
        assert s1.get_reviewer_stats("id:10") is None
        assert s1.get_review_tally() == {}


def test_b4_quest_progress_matches_main_entered_papers(tmp_path: Path) -> None:
    quest = {"slug": "q-probe", "status": "active", "pmcids": ["PMC1", "PMC2"], "goal_count": None}
    main = _evaluate_quests(
        [quest],
        papers_by_id={
            "PMC1": {"title": "t", "contributor": "x"},
            "PMC2": {"title": "t", "contributor": "x"},
        },
    )[0]
    with IncrementalReviewsStore(tmp_path / "b4.db") as s:
        s.apply_batch(
            verification_upserts=[VerificationRecord("PMC1", "c1"), VerificationRecord("PMC2", "c1")],
            quest_defs=[QuestDefinition("q-probe", ("PMC1", "PMC2"))],
        )
        got = s.get_quest_progress("q-probe")
        assert got["completed_papers"] == main["completed"] == 2
        assert got["entered_papers"] == main["entered_count"] == 2
        assert got["progress_status"] == main["progress_status"] == "completed"
        assert got["is_complete"] is True

        # Removing a paper from entered_papers decrements when it has no verification row.
        s.apply_batch(
            entered_papers=["PMC3"],
            quest_defs=[QuestDefinition("q-cap", ("PMC1", "PMC2", "PMC3"), goal_count=2)],
        )
        qcap = s.get_quest_progress("q-cap")
        assert qcap["entered_papers"] == 3
        assert qcap["completed_papers"] == 2
        assert qcap["is_complete"] is True

        s.apply_batch(removed_papers=["PMC3"])
        qcap2 = s.get_quest_progress("q-cap")
        assert qcap2["entered_papers"] == 2
        assert qcap2["completed_papers"] == 2
        assert qcap2["is_complete"] is True


def test_hub_reviewer_self_edit_mutant_killers_and_cleanup(tmp_path: Path) -> None:
    with IncrementalReviewsStore(tmp_path / "hub.db") as store:
        batch = [
            ReviewRecord(f"PMC20{i:02d}", "c01", "HubUser", "agrees", reviewer_id=777, caught_plant=True, is_current=True)
            for i in range(25)
        ]
        store.apply_batch(review_upserts=batch)
        assert store.get_reviewer_stats("id:777")["total_reviews"] == 25
        assert store.get_reviewer_stats("id:777")["reviews"] == 25

        # Same reviewer edits own verdict -> must NOT count as disagreement.
        res = store.apply_batch(
            review_upserts=[
                ReviewRecord("PMC2000", "c01", "hubuser", "conflicts", reviewer_id=777, caught_plant=True, is_current=True)
            ]
        )
        assert res.disagreement_delta == 0
        assert res.reviewers_touched == 1
        assert store.disagreed_claims() == []
        stats = store.get_reviewer_stats("id:777")
        assert stats["total_reviews"] == 25
        assert stats["agrees_count"] == 24
        assert stats["conflicts_count"] == 1
        assert stats["reviewer"] == "hubuser"

        # Casefolded login reviewer key without reviewer_id.
        assert make_reviewer_key("Alice") == "alice"
        store.apply_batch(
            review_upserts=[ReviewRecord("PMC2050", "c01", "Alice", "agrees", caught_plant=True, is_current=True)]
        )
        assert store.get_reviewer_stats("ALICE")["total_reviews"] == 1
        store.apply_batch(review_deletes=[("PMC2050", "c01", "ALICE")])
        assert store.get_reviewer_stats("alice") is None

        # data_supports="no" with verdict="agrees" triggers disputed and increments data_checked + data_unsupported.
        store.apply_batch(
            verification_upserts=[VerificationRecord("PMC2090", "c01", status="machine_verified")],
            review_upserts=[
                ReviewRecord(
                    "PMC2090", "c01", "DataRev", "agrees", reviewer_id=501,
                    data_supports="no", caught_plant=True, is_current=True,
                ),
                ReviewRecord(
                    "PMC2091", "c01", "DataRev", "agrees", reviewer_id=501,
                    data_supports="unclear", caught_plant=True, is_current=True,
                ),
            ],
        )
        assert store.get_paper_summary("PMC2090")["verifications"][0]["effective_status"] == "disputed"
        dr = store.get_reviewer_stats("id:501")
        assert dr["data_checked_count"] == 1
        assert dr["data_unsupported_count"] == 1

        # high_conflict_differ requires >= HIGH_CONFLICT_MIN_REVIEWERS (2) distinct PLANT-CATCHING supporters.
        store.apply_batch(
            review_upserts=[
                ReviewRecord("PMC2092", "c01", "S1", "agrees", reviewer_id=601, caught_plant=True, is_current=True),
                ReviewRecord("PMC2092", "c01", "S2", "agrees", reviewer_id=602, caught_plant=False, is_current=True),
                ReviewRecord("PMC2092", "c01", "C1", "conflicts", reviewer_id=603, caught_plant=True, is_current=True),
            ]
        )
        d92 = store.get_paper_summary("PMC2092")["disagreements"][0]
        assert d92["reviews_differ"] is True
        assert d92["high_conflict_differ"] is False

        store.apply_batch(
            review_upserts=[
                ReviewRecord("PMC2092", "c01", "S2", "agrees", reviewer_id=602, caught_plant=True, is_current=True),
            ]
        )
        assert store.get_paper_summary("PMC2092")["disagreements"][0]["high_conflict_differ"] is True

        # Different claims_key versions do NOT disagree.
        res2 = store.apply_batch(
            review_upserts=[
                ReviewRecord(
                    "PMC2000", "c01", "Other", "agrees", reviewer_id=888,
                    claims_key="content:" + "b" * 64, caught_plant=True, is_current=True,
                )
            ]
        )
        assert res2.disagreement_delta == 0
        assert ("PMC2000", "c01") not in store.disagreed_claims()

        # Missed plant: support ignored, dispute counted.
        store.apply_batch(
            verification_upserts=[VerificationRecord("PMC2099", "c01", status="machine_verified")],
            review_upserts=[
                ReviewRecord("PMC2099", "c01", "Missed", "agrees", reviewer_id=999, caught_plant=False, is_current=True)
            ],
        )
        assert store.get_paper_summary("PMC2099")["verifications"][0]["effective_status"] == "machine_verified"
        store.apply_batch(
            review_upserts=[
                ReviewRecord("PMC2099", "c01", "Missed", "conflicts", reviewer_id=999, caught_plant=False, is_current=True)
            ],
        )
        assert store.get_paper_summary("PMC2099")["verifications"][0]["effective_status"] == "disputed"

        # Stale review: support ignored, overclaim dispute counted.
        store.apply_batch(
            verification_upserts=[VerificationRecord("PMC2098", "c01", status="machine_verified")],
            review_upserts=[
                ReviewRecord("PMC2098", "c01", "Stale", "agrees", reviewer_id=998, caught_plant=True, is_current=False)
            ],
        )
        assert store.get_paper_summary("PMC2098")["verifications"][0]["effective_status"] == "machine_verified"
        store.apply_batch(
            review_upserts=[
                ReviewRecord(
                    "PMC2098", "c01", "Stale", "different_form", reviewer_id=998,
                    overclaim=True, caught_plant=True, is_current=False,
                )
            ],
        )
        assert store.get_paper_summary("PMC2098")["verifications"][0]["effective_status"] == "disputed"

        # Archived quest stays archived and is_complete=False even when all papers entered.
        store.apply_batch(
            verification_upserts=[VerificationRecord("PMC2097", "c01", status="machine_verified")],
            quest_defs=[QuestDefinition("q-arch", ("PMC2097",), status="archived")],
        )
        arch = store.get_quest_progress("q-arch")
        assert arch["completed_papers"] == 1
        assert arch["progress_status"] == "archived"
        assert arch["is_complete"] is False

        # Delete ALL reviews for HubUser -> reviewer_stats and disagreement rows removed.
        store.apply_batch(review_deletes=[(f"PMC20{i:02d}", "c01", "id:777") for i in range(25)])
        assert store.get_reviewer_stats("id:777") is None
        assert store.get_paper_summary("PMC2005")["disagreements"] == []
        assert store.get_paper_summary("PMC2005")["reviews"] == []


def test_symlink_refusal_db_and_sidecars(tmp_path: Path) -> None:
    target = tmp_path / "real.db"
    target.write_bytes(b"")

    link_db = tmp_path / "link.db"
    os.symlink(target, link_db)
    with pytest.raises(ReviewsStoreError, match="symbolic link"):
        IncrementalReviewsStore(link_db)

    for suffix in ("-wal", "-shm", "-journal"):
        db_p = tmp_path / f"sidecar_{suffix[1:]}.db"
        side_target = tmp_path / f"target_{suffix[1:]}"
        side_target.write_bytes(b"")
        os.symlink(side_target, Path(f"{db_p}{suffix}"))
        with pytest.raises(ReviewsStoreError, match="symbolic link"):
            IncrementalReviewsStore(db_p)

    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    os.symlink(real_dir, link_dir)
    with pytest.raises(ReviewsStoreError, match="parent directory"):
        IncrementalReviewsStore(link_dir / "store.db")


def test_schema_version_mismatch_and_missing_meta(tmp_path: Path) -> None:
    db_path = tmp_path / "ver.db"
    with IncrementalReviewsStore(db_path):
        pass

    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE schema_meta SET value = ? WHERE key = 'schema_version'", (str(SCHEMA_VERSION + 99),))
    conn.commit()
    conn.close()

    with pytest.raises(ReviewsStoreError, match="schema version mismatch"):
        IncrementalReviewsStore(db_path)

    bare_db = tmp_path / "bare.db"
    conn2 = sqlite3.connect(bare_db)
    conn2.execute("CREATE TABLE paper_reviews (paper_id TEXT)")
    conn2.commit()
    conn2.close()

    with pytest.raises(ReviewsStoreError, match="missing schema_version"):
        IncrementalReviewsStore(bare_db)


def test_validation_rejects_bad_and_duplicate_inputs(tmp_path: Path) -> None:
    with IncrementalReviewsStore(tmp_path / "val.db") as store:
        with pytest.raises(ReviewsStoreError, match="must not contain text fields"):
            store.apply_batch(
                review_upserts=[
                    {
                        "paper_id": "PMC1", "claim_id": "c1", "reviewer": "alice",
                        "verdict": "agrees", "caught_plant": True, "is_current": True, "quote": "nope",
                    }
                ]
            )
        with pytest.raises(ReviewsStoreError, match="must not contain text fields"):
            store.apply_batch(
                review_upserts=[
                    {
                        "paper_id": "PMC1", "claim_id": "c1", "reviewer": "alice",
                        "verdict": "agrees", "caught_plant": True, "is_current": True, "evidence_summary": "nope",
                    }
                ]
            )
        with pytest.raises(ReviewsStoreError, match="duplicate review upsert"):
            store.apply_batch(
                review_upserts=[
                    ReviewRecord("PMC1", "c1", "Alice", "agrees", reviewer_id=1, caught_plant=True, is_current=True),
                    ReviewRecord("PMC1", "c1", "alice", "conflicts", reviewer_id=1, caught_plant=True, is_current=True),
                ]
            )
        with pytest.raises(ReviewsStoreError, match="conflicting review upsert and delete"):
            store.apply_batch(
                review_upserts=[
                    ReviewRecord("PMC1", "c1", "Alice", "agrees", reviewer_id=1, caught_plant=True, is_current=True)
                ],
                review_deletes=[("PMC1", "c1", "id:1")],
            )
        with pytest.raises(ReviewsStoreError, match="invalid verdict"):
            store.apply_batch(
                review_upserts=[ReviewRecord("PMC1", "c1", "Alice", "maybe", caught_plant=True, is_current=True)]
            )
        with pytest.raises(ReviewsStoreError, match="reviewer_id"):
            store.apply_batch(
                review_upserts=[
                    ReviewRecord("PMC1", "c1", "Alice", "agrees", reviewer_id=True, caught_plant=True, is_current=True)
                ]
            )
        with pytest.raises(ReviewsStoreError, match="filing_rank"):
            store.apply_batch(
                review_upserts=[
                    ReviewRecord(
                        "PMC1", "c1", "Alice", "agrees", reviewer_id=1,
                        caught_plant=True, is_current=True, filing_rank=True,
                    )
                ]
            )
        with pytest.raises(ReviewsStoreError, match="exceeds paper_ids"):
            store.apply_batch(quest_defs=[QuestDefinition("q-bad", ("PMC1",), goal_count=2)])
        with pytest.raises(ReviewsStoreError, match="conflicting entered and removed"):
            store.apply_batch(entered_papers=["PMC1"], removed_papers=["PMC1"])
        assert all(v == 0 for v in store.stats().values())


def test_rollback_on_mid_batch_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with IncrementalReviewsStore(tmp_path / "rb.db") as store:
        store.apply_batch(
            review_upserts=[
                ReviewRecord("PMC10", "c01", "Alice", "agrees", reviewer_id=1, caught_plant=True, is_current=True)
            ],
            verification_upserts=[VerificationRecord("PMC10", "c01", status="machine_verified")],
            quest_defs=[QuestDefinition("q-rb", ("PMC10", "PMC11"), goal_count=2)],
        )
        before = store.snapshot()

        def boom(paper_id: str, claim_id: str):
            raise RuntimeError("injected mid-batch failure")

        monkeypatch.setattr(store, "_recompute_claim_disagreement", boom)
        with pytest.raises(RuntimeError, match="injected mid-batch failure"):
            store.apply_batch(
                review_upserts=[
                    ReviewRecord("PMC11", "c01", "Bob", "conflicts", reviewer_id=2, caught_plant=True, is_current=True)
                ],
                verification_upserts=[VerificationRecord("PMC11", "c01", status="machine_verified")],
            )

        assert store.snapshot() == before
        assert store._conn.in_transaction is False
