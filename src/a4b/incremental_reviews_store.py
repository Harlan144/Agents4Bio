"""Incremental SQLite store for paper reviews, disagreement, verification, and quest progress (KAN-395)."""

from __future__ import annotations

from a4b._sqlite import sqlite3  # must precede pyarrow

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import stat
import time
from typing import Any

from a4b.quests import QUEST_SLUG_RE, QUEST_STATUSES
from a4b.reviews import HIGH_CONFLICT_MIN_REVIEWERS, SUPPORT_VERDICTS, VERDICTS
from a4b.verification import (
    DEFAULT_VERIFICATION_STATUS,
    _is_disputed_verdict,
    derive_claim_verification_status,
)

SCHEMA_VERSION = 2
SQLITE_BUSY_TIMEOUT_MS = 5000

ALLOWED_BASE_VERIFICATION_STATUSES = frozenset({"unverified", "machine_verified"})
_DATA_SUPPORTS_VALUES = frozenset({"yes", "no", "unclear"})
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_FORBIDDEN_TEXT_FIELDS = frozenset({"quote", "evidence_summary", "note", "notes", "rationale"})
_REVIEW_RECORD_KEYS = frozenset({
    "paper_id",
    "claim_id",
    "reviewer",
    "reviewer_id",
    "claims_key",
    "verdict",
    "overclaim",
    "data_supports",
    "caught_plant",
    "is_current",
    "filing_rank",
    "dispute_rank",
})
_REVIEW_DELETE_KEYS = frozenset({"paper_id", "claim_id", "reviewer_key", "reviewer", "reviewer_id"})
_REVIEW_FILING_KEYS = frozenset({"paper_id", "reviewer", "reviewer_id", "has_plant", "caught", "earns"})
_REVIEW_FILING_DELETE_KEYS = frozenset({"paper_id", "reviewer_key", "reviewer", "reviewer_id"})
_VERIFICATION_RECORD_KEYS = frozenset({
    "paper_id",
    "claim_id",
    "status",
    "machine_verified",
    "claims_content_sha256",
})
_VERIFICATION_DELETE_KEYS = frozenset({"paper_id", "claim_id"})
_QUEST_DEF_KEYS = frozenset({"quest_id", "paper_ids", "goal_count", "status"})
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


class ReviewsStoreError(ValueError):
    """Raised when the incremental reviews store encounters invalid inputs or unsafe state."""


@dataclass(frozen=True)
class ReviewRecord:
    paper_id: str
    claim_id: str
    reviewer: str
    verdict: str
    reviewer_id: int | None = None
    claims_key: str = "current"
    overclaim: bool = False
    data_supports: str | None = None
    caught_plant: bool = field(kw_only=True)
    is_current: bool = field(kw_only=True)
    filing_rank: int | None = None
    dispute_rank: int | None = None


@dataclass(frozen=True)
class ReviewFilingRecord:
    paper_id: str
    reviewer: str
    has_plant: bool
    caught: bool
    earns: bool
    reviewer_id: int | None = None


@dataclass(frozen=True)
class VerificationRecord:
    paper_id: str
    claim_id: str
    status: str = DEFAULT_VERIFICATION_STATUS
    machine_verified: bool | None = None
    claims_content_sha256: str | None = None


@dataclass(frozen=True)
class QuestDefinition:
    quest_id: str
    paper_ids: tuple[str, ...]
    goal_count: int | None = None
    status: str = "active"


@dataclass(frozen=True)
class ReviewsBatchResult:
    elapsed_ms: float
    papers_touched: int
    reviews_upserted: int
    reviews_deleted: int
    verifications_upserted: int
    verifications_deleted: int
    reviewers_touched: int
    claims_recomputed: int
    quests_touched: int
    disagreement_delta: int


@dataclass(frozen=True)
class _NormalizedReview:
    paper_id: str
    claim_id: str
    reviewer_key: str
    reviewer: str
    reviewer_id: int | None
    claims_key: str
    verdict: str
    overclaim: int
    data_supports: str | None
    caught_plant: int
    is_current: int
    filing_rank: int | None
    dispute_rank: int | None


@dataclass(frozen=True)
class _NormalizedFiling:
    paper_id: str
    reviewer_key: str
    reviewer: str
    reviewer_id: int | None
    login_key: str
    has_plant: int
    caught: int
    earns: int


@dataclass(frozen=True)
class _NormalizedVerification:
    paper_id: str
    claim_id: str
    base_status: str
    machine_verified: int
    claims_content_sha256: str | None


@dataclass(frozen=True)
class _NormalizedQuest:
    quest_id: str
    paper_ids: tuple[str, ...]
    total_required: int
    manifest_status: str


def _clean_id(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise ReviewsStoreError(f"{field_name} must be a non-empty string, got {type(value).__name__}")
    if _CONTROL_RE.search(value):
        raise ReviewsStoreError(f"{field_name} contains control characters")
    cleaned = value.strip()
    if not cleaned:
        raise ReviewsStoreError(f"{field_name} must be a non-empty string")
    return cleaned


def _clean_optional_reviewer_id(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ReviewsStoreError(f"reviewer_id must be a positive integer or None, got {value!r}")
    return value


def _clean_optional_rank(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ReviewsStoreError(f"{field_name} must be a non-negative integer or None, got {value!r}")
    return value


def make_reviewer_key(reviewer: str, reviewer_id: int | None = None) -> str:
    """Return canonical actor key matching review disagreement identity rules."""
    rid = _clean_optional_reviewer_id(reviewer_id)
    if rid is not None:
        return f"id:{rid}"
    return _clean_id(reviewer, "reviewer").casefold()


def _reject_forbidden_and_unknown(mapping: Mapping[str, Any], allowed: frozenset[str], label: str) -> None:
    forbidden = sorted(k for k in mapping if k in _FORBIDDEN_TEXT_FIELDS)
    if forbidden:
        raise ReviewsStoreError(f"{label} must not contain text fields: {forbidden}")
    unknown = sorted(k for k in mapping if k not in allowed)
    if unknown:
        raise ReviewsStoreError(f"{label} has unknown fields: {unknown}")


def _require_bool(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ReviewsStoreError(f"{field_name} must be a boolean, got {value!r}")
    return value


def _normalize_review(item: ReviewRecord | Mapping[str, Any]) -> _NormalizedReview:
    if isinstance(item, ReviewRecord):
        raw: Mapping[str, Any] = {
            "paper_id": item.paper_id,
            "claim_id": item.claim_id,
            "reviewer": item.reviewer,
            "reviewer_id": item.reviewer_id,
            "claims_key": item.claims_key,
            "verdict": item.verdict,
            "overclaim": item.overclaim,
            "data_supports": item.data_supports,
            "caught_plant": item.caught_plant,
            "is_current": item.is_current,
            "filing_rank": item.filing_rank,
            "dispute_rank": item.dispute_rank,
        }
    elif isinstance(item, Mapping):
        _reject_forbidden_and_unknown(item, _REVIEW_RECORD_KEYS, "review upsert")
        raw = item
    else:
        raise ReviewsStoreError(f"review upsert must be a ReviewRecord or mapping, got {type(item).__name__}")

    if "caught_plant" not in raw:
        raise ReviewsStoreError("review upsert requires explicit boolean caught_plant")
    if "is_current" not in raw:
        raise ReviewsStoreError("review upsert requires explicit boolean is_current")

    paper_id = _clean_id(raw.get("paper_id"), "paper_id")
    claim_id = _clean_id(raw.get("claim_id"), "claim_id")
    reviewer = _clean_id(raw.get("reviewer"), "reviewer")
    reviewer_id = _clean_optional_reviewer_id(raw.get("reviewer_id"))
    claims_key = _clean_id(raw.get("claims_key", "current"), "claims_key")
    verdict = raw.get("verdict")
    if not isinstance(verdict, str) or verdict not in VERDICTS:
        raise ReviewsStoreError(f"invalid verdict {verdict!r}; expected one of {list(VERDICTS)}")
    overclaim = _require_bool(raw.get("overclaim", False), "overclaim")
    data_supports = raw.get("data_supports")
    if data_supports is not None and (not isinstance(data_supports, str) or data_supports not in _DATA_SUPPORTS_VALUES):
        raise ReviewsStoreError(
            f"invalid data_supports {data_supports!r}; expected None or one of {sorted(_DATA_SUPPORTS_VALUES)}"
        )
    caught_plant = _require_bool(raw["caught_plant"], "caught_plant")
    is_current = _require_bool(raw["is_current"], "is_current")
    filing_rank = _clean_optional_rank(raw.get("filing_rank"), "filing_rank")
    dispute_rank = _clean_optional_rank(raw.get("dispute_rank"), "dispute_rank")

    return _NormalizedReview(
        paper_id=paper_id,
        claim_id=claim_id,
        reviewer_key=make_reviewer_key(reviewer, reviewer_id),
        reviewer=reviewer,
        reviewer_id=reviewer_id,
        claims_key=claims_key,
        verdict=verdict,
        overclaim=int(overclaim),
        data_supports=data_supports,
        caught_plant=int(caught_plant),
        is_current=int(is_current),
        filing_rank=filing_rank,
        dispute_rank=dispute_rank,
    )


def _normalize_filing(item: ReviewFilingRecord | Mapping[str, Any]) -> _NormalizedFiling:
    if isinstance(item, ReviewFilingRecord):
        raw: Mapping[str, Any] = {
            "paper_id": item.paper_id,
            "reviewer": item.reviewer,
            "reviewer_id": item.reviewer_id,
            "has_plant": item.has_plant,
            "caught": item.caught,
            "earns": item.earns,
        }
    elif isinstance(item, Mapping):
        _reject_forbidden_and_unknown(item, _REVIEW_FILING_KEYS, "review filing")
        raw = item
    else:
        raise ReviewsStoreError(
            f"review filing must be a ReviewFilingRecord or mapping, got {type(item).__name__}"
        )

    for req_flag in ("has_plant", "caught", "earns"):
        if req_flag not in raw:
            raise ReviewsStoreError(f"review filing requires explicit boolean {req_flag}")
    paper_id = _clean_id(raw.get("paper_id"), "paper_id")
    reviewer = _clean_id(raw.get("reviewer"), "reviewer")
    reviewer_id = _clean_optional_reviewer_id(raw.get("reviewer_id"))
    has_plant = _require_bool(raw["has_plant"], "has_plant")
    caught = _require_bool(raw["caught"], "caught")
    earns = _require_bool(raw["earns"], "earns")
    if caught and not has_plant:
        raise ReviewsStoreError("review filing cannot mark caught=True when has_plant=False")
    if has_plant and not caught and earns:
        raise ReviewsStoreError("review filing with missed plant cannot mark earns=True")

    return _NormalizedFiling(
        paper_id=paper_id,
        reviewer_key=make_reviewer_key(reviewer, reviewer_id),
        reviewer=reviewer,
        reviewer_id=reviewer_id,
        login_key=reviewer.casefold(),
        has_plant=int(has_plant),
        caught=int(caught),
        earns=int(earns),
    )


def _normalize_filing_delete(item: tuple[str, str] | Mapping[str, Any]) -> tuple[str, str]:
    if isinstance(item, Mapping):
        _reject_forbidden_and_unknown(item, _REVIEW_FILING_DELETE_KEYS, "review filing delete")
        paper_id = _clean_id(item.get("paper_id"), "paper_id")
        if "reviewer_key" in item and item["reviewer_key"] is not None:
            if "reviewer" in item or "reviewer_id" in item:
                raise ReviewsStoreError(
                    "review filing delete must specify either reviewer_key or reviewer/reviewer_id, not both"
                )
            rk = _clean_id(item["reviewer_key"], "reviewer_key")
            reviewer_key = rk if rk.startswith("id:") else rk.casefold()
        elif "reviewer_id" in item and item["reviewer_id"] is not None:
            reviewer_key = make_reviewer_key(str(item.get("reviewer") or ""), item["reviewer_id"])
        elif "reviewer" in item:
            reviewer_key = make_reviewer_key(_clean_id(item["reviewer"], "reviewer"), None)
        else:
            raise ReviewsStoreError("review filing delete requires reviewer_key, reviewer, or reviewer_id")
        return (paper_id, reviewer_key)
    if isinstance(item, tuple) and len(item) == 2:
        paper_id = _clean_id(item[0], "paper_id")
        raw_rk = item[1]
        if isinstance(raw_rk, bool):
            raise ReviewsStoreError(f"reviewer_key must be a string or positive int, got {raw_rk!r}")
        if isinstance(raw_rk, int):
            reviewer_key = make_reviewer_key("", raw_rk)
        else:
            cleaned_rk = _clean_id(raw_rk, "reviewer_key")
            reviewer_key = cleaned_rk if cleaned_rk.startswith("id:") else cleaned_rk.casefold()
        return (paper_id, reviewer_key)
    raise ReviewsStoreError("review filing delete must be a (paper_id, reviewer_key) tuple or mapping")


def _normalize_review_delete(item: tuple[str, str, str] | Mapping[str, Any]) -> tuple[str, str, str]:
    if isinstance(item, Mapping):
        _reject_forbidden_and_unknown(item, _REVIEW_DELETE_KEYS, "review delete")
        paper_id = _clean_id(item.get("paper_id"), "paper_id")
        claim_id = _clean_id(item.get("claim_id"), "claim_id")
        if "reviewer_key" in item and item["reviewer_key"] is not None:
            if "reviewer" in item or "reviewer_id" in item:
                raise ReviewsStoreError("review delete must specify either reviewer_key or reviewer/reviewer_id, not both")
            rk = _clean_id(item["reviewer_key"], "reviewer_key")
            reviewer_key = rk if rk.startswith("id:") else rk.casefold()
        elif "reviewer_id" in item and item["reviewer_id"] is not None:
            reviewer_key = make_reviewer_key(str(item.get("reviewer") or ""), item["reviewer_id"])
        elif "reviewer" in item:
            reviewer_key = make_reviewer_key(_clean_id(item["reviewer"], "reviewer"), None)
        else:
            raise ReviewsStoreError("review delete requires reviewer_key, reviewer, or reviewer_id")
        return (paper_id, claim_id, reviewer_key)
    if isinstance(item, tuple) and len(item) == 3:
        paper_id = _clean_id(item[0], "paper_id")
        claim_id = _clean_id(item[1], "claim_id")
        raw_rk = item[2]
        if isinstance(raw_rk, bool):
            raise ReviewsStoreError(f"reviewer_key must be a string or positive int, got {raw_rk!r}")
        if isinstance(raw_rk, int):
            reviewer_key = make_reviewer_key("", raw_rk)
        else:
            cleaned_rk = _clean_id(raw_rk, "reviewer_key")
            reviewer_key = cleaned_rk if cleaned_rk.startswith("id:") else cleaned_rk.casefold()
        return (paper_id, claim_id, reviewer_key)
    raise ReviewsStoreError("review delete must be a (paper_id, claim_id, reviewer_key) tuple or mapping")


def _normalize_verification(item: VerificationRecord | Mapping[str, Any]) -> _NormalizedVerification:
    if isinstance(item, VerificationRecord):
        raw: Mapping[str, Any] = {
            "paper_id": item.paper_id,
            "claim_id": item.claim_id,
            "status": item.status,
            "machine_verified": item.machine_verified,
            "claims_content_sha256": item.claims_content_sha256,
        }
    elif isinstance(item, Mapping):
        _reject_forbidden_and_unknown(item, _VERIFICATION_RECORD_KEYS, "verification upsert")
        raw = item
    else:
        raise ReviewsStoreError(
            f"verification upsert must be a VerificationRecord or mapping, got {type(item).__name__}"
        )

    paper_id = _clean_id(raw.get("paper_id"), "paper_id")
    claim_id = _clean_id(raw.get("claim_id"), "claim_id")
    status = raw.get("status", DEFAULT_VERIFICATION_STATUS)
    if not isinstance(status, str) or status not in ALLOWED_BASE_VERIFICATION_STATUSES:
        raise ReviewsStoreError(
            f"invalid base verification status {status!r}; expected one of "
            f"{sorted(ALLOWED_BASE_VERIFICATION_STATUSES)}"
        )
    mv_raw = raw.get("machine_verified")
    expected_mv = status == "machine_verified"
    if mv_raw is None:
        machine_verified = expected_mv
    else:
        machine_verified = _require_bool(mv_raw, "machine_verified")
        if machine_verified != expected_mv:
            raise ReviewsStoreError(
                f"inconsistent verification base status {status!r} with machine_verified={machine_verified!r}"
            )
    content_sha = raw.get("claims_content_sha256")
    if content_sha is not None and (not isinstance(content_sha, str) or not _HEX64_RE.fullmatch(content_sha)):
        raise ReviewsStoreError(f"invalid claims_content_sha256 {content_sha!r}")

    return _NormalizedVerification(
        paper_id=paper_id,
        claim_id=claim_id,
        base_status=status,
        machine_verified=int(machine_verified),
        claims_content_sha256=content_sha,
    )


def _normalize_verification_delete(item: tuple[str, str] | Mapping[str, Any]) -> tuple[str, str]:
    if isinstance(item, Mapping):
        _reject_forbidden_and_unknown(item, _VERIFICATION_DELETE_KEYS, "verification delete")
        return (_clean_id(item.get("paper_id"), "paper_id"), _clean_id(item.get("claim_id"), "claim_id"))
    if isinstance(item, tuple) and len(item) == 2:
        return (_clean_id(item[0], "paper_id"), _clean_id(item[1], "claim_id"))
    raise ReviewsStoreError("verification delete must be a (paper_id, claim_id) tuple or mapping")


def _normalize_quest(item: QuestDefinition | Mapping[str, Any]) -> _NormalizedQuest:
    if isinstance(item, QuestDefinition):
        raw: Mapping[str, Any] = {
            "quest_id": item.quest_id,
            "paper_ids": item.paper_ids,
            "goal_count": item.goal_count,
            "status": item.status,
        }
    elif isinstance(item, Mapping):
        _reject_forbidden_and_unknown(item, _QUEST_DEF_KEYS, "quest definition")
        raw = item
    else:
        raise ReviewsStoreError(f"quest definition must be a QuestDefinition or mapping, got {type(item).__name__}")

    quest_id = _clean_id(raw.get("quest_id"), "quest_id")
    if not QUEST_SLUG_RE.fullmatch(quest_id):
        raise ReviewsStoreError(f"invalid quest_id {quest_id!r}; must match {QUEST_SLUG_RE.pattern}")
    status = raw.get("status", "active")
    if not isinstance(status, str) or status not in QUEST_STATUSES:
        raise ReviewsStoreError(f"invalid quest status {status!r}; expected one of {list(QUEST_STATUSES)}")
    raw_pids = raw.get("paper_ids")
    if not isinstance(raw_pids, (list, tuple)) or not raw_pids:
        raise ReviewsStoreError(f"quest {quest_id!r} paper_ids must be a non-empty list or tuple")
    seen: set[str] = set()
    paper_ids: list[str] = []
    for pid in raw_pids:
        cleaned = _clean_id(pid, f"quest {quest_id!r} paper_id")
        if cleaned in seen:
            raise ReviewsStoreError(f"quest {quest_id!r} has duplicate paper_id {cleaned!r}")
        seen.add(cleaned)
        paper_ids.append(cleaned)
    raw_goal = raw.get("goal_count")
    if raw_goal is None:
        total_required = len(paper_ids)
    else:
        if isinstance(raw_goal, bool) or not isinstance(raw_goal, int) or raw_goal < 1:
            raise ReviewsStoreError(f"quest {quest_id!r} goal_count must be a positive integer, got {raw_goal!r}")
        if raw_goal > len(paper_ids):
            raise ReviewsStoreError(
                f"quest {quest_id!r} goal_count ({raw_goal}) exceeds paper_ids length ({len(paper_ids)})"
            )
        total_required = raw_goal
    return _NormalizedQuest(
        quest_id=quest_id,
        paper_ids=tuple(paper_ids),
        total_required=total_required,
        manifest_status=status,
    )


def _check_safe_db_path(db_path: Path) -> None:
    if db_path.parent.is_symlink():
        raise ReviewsStoreError(f"database parent directory must not be a symbolic link: {db_path.parent}")
    for candidate in (db_path, *(Path(f"{db_path}{suffix}") for suffix in _SIDECAR_SUFFIXES)):
        if candidate.is_symlink():
            raise ReviewsStoreError(f"refusing symbolic link database path: {candidate}")
        try:
            st = os.lstat(candidate)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            raise ReviewsStoreError(f"refusing symbolic link database path: {candidate}")
        if not stat.S_ISREG(st.st_mode):
            raise ReviewsStoreError(f"database path is not a regular file: {candidate}")


def _quest_progress_fields(
    manifest_status: str, entered_papers: int, total_required: int
) -> tuple[int, str, int]:
    completed_papers = min(entered_papers, total_required)
    if manifest_status == "archived":
        return completed_papers, "archived", 0
    if manifest_status == "completed" or entered_papers >= total_required:
        return completed_papers, "completed", 1
    return completed_papers, "active", 0


def _reviewer_delta(row: tuple[str, int, str | None, int]) -> tuple[int, ...]:
    """Return per-claim counter vector for (verdict, overclaim, data_supports, caught_plant)."""
    verdict, overclaim, data_supports, caught_plant = row
    return (
        1,
        int(verdict == "agrees"),
        int(verdict == "different_form"),
        int(verdict == "conflicts"),
        int(verdict == "cannot_check"),
        int(bool(overclaim)),
        int(data_supports in ("yes", "no")),
        int(data_supports == "no"),
        int(bool(caught_plant)),
    )


def _add_vec(base: list[int], delta: Sequence[int], sign: int) -> None:
    for i, val in enumerate(delta):
        base[i] += sign * val


def _review_rows_to_verdicts(rows: Sequence[tuple[Any, ...]]) -> list[dict[str, Any]]:
    """Convert paper_reviews rows into verdicts matching collect_current_claim_verdicts semantics."""
    verdicts: list[dict[str, Any]] = []
    current_supported = False
    best_support_rank: int | None = None
    edited_stale_disputes: list[tuple[dict[str, Any], int | None]] = []

    for row in rows:
        verdict, overclaim, data_supports, caught_plant, is_current, filing_rank, dispute_rank = row
        rec: dict[str, Any] = {"verdict": verdict, "overclaim": bool(overclaim)}
        if data_supports is not None:
            rec["data_supports"] = data_supports
        disputed = _is_disputed_verdict(rec)
        eff_dispute_rank = dispute_rank if dispute_rank is not None else filing_rank
        if is_current:
            if disputed:
                verdicts.append(rec)
            elif caught_plant and verdict in SUPPORT_VERDICTS:
                verdicts.append(rec)
                current_supported = True
                if filing_rank is not None and (best_support_rank is None or filing_rank > best_support_rank):
                    best_support_rank = filing_rank
        elif disputed:
            edited_stale_disputes.append((rec, eff_dispute_rank))

    for rec, d_rank in edited_stale_disputes:
        if d_rank is not None and best_support_rank is not None:
            cleared = best_support_rank > d_rank
        else:
            cleared = current_supported and d_rank is None
        if not cleared:
            verdicts.append(rec)
    return verdicts


class IncrementalReviewsStore:
    """Persistent SQLite store maintaining review tallies, disagreement, verification, and quests in O(batch) time."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        _check_safe_db_path(self.db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        _check_safe_db_path(self.db_path)
        self._conn = sqlite3.connect(self.db_path, isolation_level=None)
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
            self._init_schema()
        except BaseException:
            self._conn.close()
            raise

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> IncrementalReviewsStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _begin(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    def _rollback_if_active(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("ROLLBACK")

    def _init_schema(self) -> None:
        ddl_statements = (
            """
            CREATE TABLE IF NOT EXISTS schema_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS paper_reviews (
                paper_id TEXT NOT NULL,
                claim_id TEXT NOT NULL,
                reviewer_key TEXT NOT NULL,
                reviewer TEXT NOT NULL,
                reviewer_id INTEGER,
                claims_key TEXT NOT NULL,
                verdict TEXT NOT NULL CHECK (verdict IN ('agrees', 'different_form', 'conflicts', 'cannot_check')),
                overclaim INTEGER NOT NULL DEFAULT 0 CHECK (overclaim IN (0, 1)),
                data_supports TEXT CHECK (data_supports IS NULL OR data_supports IN ('yes', 'no', 'unclear')),
                caught_plant INTEGER NOT NULL CHECK (caught_plant IN (0, 1)),
                is_current INTEGER NOT NULL CHECK (is_current IN (0, 1)),
                filing_rank INTEGER,
                dispute_rank INTEGER,
                PRIMARY KEY (paper_id, claim_id, reviewer_key)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_paper_reviews_reviewer_key
            ON paper_reviews (reviewer_key, paper_id, claim_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_paper_reviews_paper_reviewer
            ON paper_reviews (paper_id, reviewer_key, claim_id)
            """,
            """
            CREATE TABLE IF NOT EXISTS review_filings (
                paper_id TEXT NOT NULL,
                reviewer_key TEXT NOT NULL,
                reviewer TEXT NOT NULL,
                reviewer_id INTEGER,
                login_key TEXT NOT NULL,
                has_plant INTEGER NOT NULL CHECK (has_plant IN (0, 1)),
                caught INTEGER NOT NULL CHECK (caught IN (0, 1)),
                earns INTEGER NOT NULL CHECK (earns IN (0, 1)),
                is_explicit INTEGER NOT NULL CHECK (is_explicit IN (0, 1)),
                PRIMARY KEY (paper_id, reviewer_key)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_review_filings_login_key
            ON review_filings (login_key, paper_id, reviewer_key)
            """,
            """
            CREATE TABLE IF NOT EXISTS reviewer_tally (
                login_key TEXT PRIMARY KEY,
                login TEXT NOT NULL,
                reviews INTEGER NOT NULL CHECK (reviews >= 0),
                planted INTEGER NOT NULL CHECK (planted >= 0),
                caught INTEGER NOT NULL CHECK (caught >= 0)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS paper_verifications (
                paper_id TEXT NOT NULL,
                claim_id TEXT NOT NULL,
                base_status TEXT NOT NULL CHECK (base_status IN ('unverified', 'machine_verified')),
                machine_verified INTEGER NOT NULL DEFAULT 0 CHECK (machine_verified IN (0, 1)),
                claims_content_sha256 TEXT,
                effective_status TEXT NOT NULL CHECK (effective_status IN ('unverified', 'machine_verified', 'reader_verified', 'disputed')),
                PRIMARY KEY (paper_id, claim_id)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_paper_verifications_paper_status
            ON paper_verifications (paper_id, effective_status)
            """,
            """
            CREATE TABLE IF NOT EXISTS entered_papers (
                paper_id TEXT PRIMARY KEY
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS reviewer_stats (
                reviewer_key TEXT PRIMARY KEY,
                reviewer TEXT NOT NULL,
                reviewer_id INTEGER,
                total_reviews INTEGER NOT NULL CHECK (total_reviews >= 0),
                agrees_count INTEGER NOT NULL CHECK (agrees_count >= 0),
                different_form_count INTEGER NOT NULL CHECK (different_form_count >= 0),
                conflicts_count INTEGER NOT NULL CHECK (conflicts_count >= 0),
                cannot_check_count INTEGER NOT NULL CHECK (cannot_check_count >= 0),
                overclaim_count INTEGER NOT NULL CHECK (overclaim_count >= 0),
                data_checked_count INTEGER NOT NULL CHECK (data_checked_count >= 0),
                data_unsupported_count INTEGER NOT NULL CHECK (data_unsupported_count >= 0),
                caught_plant_count INTEGER NOT NULL CHECK (caught_plant_count >= 0),
                reviews INTEGER NOT NULL CHECK (reviews >= 0),
                planted INTEGER NOT NULL CHECK (planted >= 0),
                caught INTEGER NOT NULL CHECK (caught >= 0)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS paper_disagreement_summary (
                paper_id TEXT NOT NULL,
                claim_id TEXT NOT NULL,
                total_reviews INTEGER NOT NULL CHECK (total_reviews >= 1),
                support_reviewers INTEGER NOT NULL CHECK (support_reviewers >= 0),
                conflict_reviewers INTEGER NOT NULL CHECK (conflict_reviewers >= 0),
                cannot_check_count INTEGER NOT NULL CHECK (cannot_check_count >= 0),
                overclaim_count INTEGER NOT NULL CHECK (overclaim_count >= 0),
                data_checked_count INTEGER NOT NULL CHECK (data_checked_count >= 0),
                data_unsupported_count INTEGER NOT NULL CHECK (data_unsupported_count >= 0),
                reviews_differ INTEGER NOT NULL CHECK (reviews_differ IN (0, 1)),
                high_conflict_differ INTEGER NOT NULL CHECK (high_conflict_differ IN (0, 1)),
                PRIMARY KEY (paper_id, claim_id)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_disagreement_paper_differ
            ON paper_disagreement_summary (paper_id, reviews_differ)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_disagreement_only_differ
            ON paper_disagreement_summary (paper_id, claim_id)
            WHERE reviews_differ = 1
            """,
            """
            CREATE TABLE IF NOT EXISTS quest_members (
                quest_id TEXT NOT NULL,
                paper_id TEXT NOT NULL,
                PRIMARY KEY (quest_id, paper_id)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_quest_members_paper_id
            ON quest_members (paper_id, quest_id)
            """,
            """
            CREATE TABLE IF NOT EXISTS quest_progress (
                quest_id TEXT PRIMARY KEY,
                manifest_status TEXT NOT NULL CHECK (manifest_status IN ('active', 'completed', 'archived')),
                total_members INTEGER NOT NULL CHECK (total_members >= 1),
                total_required INTEGER NOT NULL CHECK (total_required >= 1),
                entered_papers INTEGER NOT NULL CHECK (entered_papers >= 0),
                completed_papers INTEGER NOT NULL CHECK (completed_papers >= 0),
                progress_status TEXT NOT NULL CHECK (progress_status IN ('active', 'completed', 'archived')),
                is_complete INTEGER NOT NULL CHECK (is_complete IN (0, 1))
            )
            """,
        )
        self._begin()
        try:
            existing_tables = {
                row[0]
                for row in self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            if existing_tables:
                if "schema_meta" not in existing_tables:
                    raise ReviewsStoreError(
                        f"existing database {self.db_path} is missing schema_version metadata"
                    )
                row = self._conn.execute(
                    "SELECT value FROM schema_meta WHERE key = 'schema_version'"
                ).fetchone()
                if row is None:
                    non_meta = existing_tables - {"schema_meta"}
                    if non_meta:
                        raise ReviewsStoreError(
                            f"existing database {self.db_path} is missing schema_version metadata"
                        )
                elif row[0] != str(SCHEMA_VERSION):
                    raise ReviewsStoreError(
                        f"schema version mismatch in {self.db_path}: expected {SCHEMA_VERSION}, found {row[0]!r}"
                    )
            for stmt in ddl_statements:
                self._conn.execute(stmt)
            self._conn.execute(
                "INSERT OR IGNORE INTO schema_meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            self._rollback_if_active()
            raise

    def _paper_is_completed(self, paper_id: str) -> bool:
        """Match quests._evaluate_quests: a quest target is done when the paper is entered."""
        if (
            self._conn.execute(
                "SELECT 1 FROM entered_papers WHERE paper_id = ? LIMIT 1",
                (paper_id,),
            ).fetchone()
            is not None
        ):
            return True
        return (
            self._conn.execute(
                "SELECT 1 FROM paper_verifications WHERE paper_id = ? LIMIT 1",
                (paper_id,),
            ).fetchone()
            is not None
        )

    def _recompute_claim_disagreement(self, paper_id: str, claim_id: str) -> tuple[int, int]:
        old_row = self._conn.execute(
            "SELECT reviews_differ FROM paper_disagreement_summary WHERE paper_id = ? AND claim_id = ?",
            (paper_id, claim_id),
        ).fetchone()
        old_differ = int(old_row[0]) if old_row is not None else 0

        rows = self._conn.execute(
            """
            SELECT reviewer_key, claims_key, verdict, overclaim, data_supports, caught_plant
            FROM paper_reviews
            WHERE paper_id = ? AND claim_id = ?
            """,
            (paper_id, claim_id),
        ).fetchall()
        if not rows:
            if old_row is not None:
                self._conn.execute(
                    "DELETE FROM paper_disagreement_summary WHERE paper_id = ? AND claim_id = ?",
                    (paper_id, claim_id),
                )
            return old_differ, 0

        supporters_all: set[str] = set()
        conflicts_all: set[str] = set()
        group_supporters: dict[str, set[str]] = defaultdict(set)
        group_conflicts: set[str] = set()
        group_plant_supporters: dict[str, set[str]] = defaultdict(set)
        group_plant_conflicts: set[str] = set()
        cannot_check_count = 0
        overclaim_count = 0
        data_checked_count = 0
        data_unsupported_count = 0

        for reviewer_key, claims_key, verdict, overclaim, data_supports, caught_plant in rows:
            if verdict in SUPPORT_VERDICTS:
                supporters_all.add(reviewer_key)
                group_supporters[claims_key].add(reviewer_key)
                if caught_plant:
                    group_plant_supporters[claims_key].add(reviewer_key)
            elif verdict == "conflicts":
                conflicts_all.add(reviewer_key)
                group_conflicts.add(claims_key)
                if caught_plant:
                    group_plant_conflicts.add(claims_key)
            else:
                cannot_check_count += 1
            if overclaim:
                overclaim_count += 1
            if data_supports in ("yes", "no"):
                data_checked_count += 1
                if data_supports == "no":
                    data_unsupported_count += 1

        reviews_differ = int(any(len(group_supporters.get(ck, ())) >= 1 for ck in group_conflicts))
        high_conflict_differ = int(
            any(
                len(group_plant_supporters.get(ck, ())) >= HIGH_CONFLICT_MIN_REVIEWERS
                for ck in group_plant_conflicts
            )
        )
        self._conn.execute(
            """
            INSERT INTO paper_disagreement_summary (
                paper_id, claim_id, total_reviews, support_reviewers, conflict_reviewers,
                cannot_check_count, overclaim_count, data_checked_count, data_unsupported_count,
                reviews_differ, high_conflict_differ
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (paper_id, claim_id) DO UPDATE SET
                total_reviews = excluded.total_reviews,
                support_reviewers = excluded.support_reviewers,
                conflict_reviewers = excluded.conflict_reviewers,
                cannot_check_count = excluded.cannot_check_count,
                overclaim_count = excluded.overclaim_count,
                data_checked_count = excluded.data_checked_count,
                data_unsupported_count = excluded.data_unsupported_count,
                reviews_differ = excluded.reviews_differ,
                high_conflict_differ = excluded.high_conflict_differ
            """,
            (
                paper_id,
                claim_id,
                len(rows),
                len(supporters_all),
                len(conflicts_all),
                cannot_check_count,
                overclaim_count,
                data_checked_count,
                data_unsupported_count,
                reviews_differ,
                high_conflict_differ,
            ),
        )
        return old_differ, reviews_differ

    def _recompute_claim_verification(self, paper_id: str, claim_id: str) -> None:
        vrow = self._conn.execute(
            """
            SELECT machine_verified
            FROM paper_verifications
            WHERE paper_id = ? AND claim_id = ?
            """,
            (paper_id, claim_id),
        ).fetchone()
        if vrow is None:
            return
        machine_verified = vrow[0]
        review_rows = self._conn.execute(
            """
            SELECT verdict, overclaim, data_supports, caught_plant, is_current, filing_rank, dispute_rank
            FROM paper_reviews
            WHERE paper_id = ? AND claim_id = ?
            """,
            (paper_id, claim_id),
        ).fetchall()
        verdicts = _review_rows_to_verdicts(review_rows)
        effective_status = derive_claim_verification_status(
            machine_verified=bool(machine_verified),
            verdicts=verdicts,
        )
        self._conn.execute(
            """
            UPDATE paper_verifications
            SET effective_status = ?
            WHERE paper_id = ? AND claim_id = ?
            """,
            (effective_status, paper_id, claim_id),
        )

    def _record_filing_delta(
        self,
        reviewer_deltas: dict[str, list[int]],
        tally_deltas: dict[str, list[int]],
        reviewer_key: str,
        login_key: str,
        earns: int,
        has_plant: int,
        caught: int,
        sign: int,
    ) -> None:
        vec = reviewer_deltas[reviewer_key]
        vec[9] += sign * int(earns)
        vec[10] += sign * int(has_plant)
        vec[11] += sign * int(caught)
        tvec = tally_deltas[login_key]
        tvec[0] += sign * int(earns)
        tvec[1] += sign * int(has_plant)
        tvec[2] += sign * int(caught)

    def _sync_derived_filing(
        self,
        paper_id: str,
        reviewer_key: str,
        reviewer_deltas: dict[str, list[int]],
        tally_deltas: dict[str, list[int]],
    ) -> None:
        existing = self._conn.execute(
            """
            SELECT reviewer, reviewer_id, login_key, has_plant, caught, earns, is_explicit
            FROM review_filings
            WHERE paper_id = ? AND reviewer_key = ?
            """,
            (paper_id, reviewer_key),
        ).fetchone()
        if existing is not None and existing[6]:
            return
        agg = self._conn.execute(
            """
            SELECT COUNT(*), MIN(caught_plant)
            FROM paper_reviews
            WHERE paper_id = ? AND reviewer_key = ?
            """,
            (paper_id, reviewer_key),
        ).fetchone()
        count = int(agg[0]) if agg is not None else 0
        if count == 0:
            if existing is not None:
                self._record_filing_delta(
                    reviewer_deltas, tally_deltas, reviewer_key, existing[2],
                    existing[5], existing[3], existing[4], -1,
                )
                self._conn.execute(
                    "DELETE FROM review_filings WHERE paper_id = ? AND reviewer_key = ?",
                    (paper_id, reviewer_key),
                )
            return

        sample = self._conn.execute(
            """
            SELECT reviewer, reviewer_id
            FROM paper_reviews
            WHERE paper_id = ? AND reviewer_key = ?
            ORDER BY claim_id
            LIMIT 1
            """,
            (paper_id, reviewer_key),
        ).fetchone()
        reviewer, reviewer_id = sample
        login_key = reviewer.casefold()
        min_caught = int(agg[1])
        has_plant = 1
        caught = min_caught
        earns = min_caught
        if existing is not None:
            self._record_filing_delta(
                reviewer_deltas, tally_deltas, reviewer_key, existing[2],
                existing[5], existing[3], existing[4], -1,
            )
        self._conn.execute(
            """
            INSERT INTO review_filings (
                paper_id, reviewer_key, reviewer, reviewer_id, login_key,
                has_plant, caught, earns, is_explicit
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT (paper_id, reviewer_key) DO UPDATE SET
                reviewer = excluded.reviewer,
                reviewer_id = excluded.reviewer_id,
                login_key = excluded.login_key,
                has_plant = excluded.has_plant,
                caught = excluded.caught,
                earns = excluded.earns,
                is_explicit = 0
            """,
            (paper_id, reviewer_key, reviewer, reviewer_id, login_key, has_plant, caught, earns),
        )
        self._record_filing_delta(
            reviewer_deltas, tally_deltas, reviewer_key, login_key, earns, has_plant, caught, +1
        )

    def _apply_reviewer_deltas(self, deltas: dict[str, list[int]]) -> None:
        for reviewer_key, vec in deltas.items():
            existing = self._conn.execute(
                """
                SELECT reviewer, reviewer_id, total_reviews, agrees_count, different_form_count,
                       conflicts_count, cannot_check_count, overclaim_count, data_checked_count,
                       data_unsupported_count, caught_plant_count, reviews, planted, caught
                FROM reviewer_stats
                WHERE reviewer_key = ?
                """,
                (reviewer_key,),
            ).fetchone()
            if existing is None:
                new_counts = list(vec)
            else:
                new_counts = [int(existing[2 + i]) + vec[i] for i in range(12)]

            if any(c < 0 for c in new_counts):
                raise ReviewsStoreError(f"negative reviewer_stats counter for {reviewer_key!r}: {new_counts}")
            if new_counts[0] == 0 and new_counts[9] == 0 and new_counts[10] == 0 and new_counts[11] == 0:
                if any(c != 0 for c in new_counts):
                    raise ReviewsStoreError(
                        f"inconsistent zero totals for {reviewer_key!r}: {new_counts}"
                    )
                if existing is not None:
                    self._conn.execute("DELETE FROM reviewer_stats WHERE reviewer_key = ?", (reviewer_key,))
                continue

            sample = self._conn.execute(
                """
                SELECT reviewer, reviewer_id
                FROM paper_reviews
                WHERE reviewer_key = ?
                ORDER BY paper_id, claim_id
                LIMIT 1
                """,
                (reviewer_key,),
            ).fetchone()
            if sample is None:
                sample = self._conn.execute(
                    """
                    SELECT reviewer, reviewer_id
                    FROM review_filings
                    WHERE reviewer_key = ?
                    ORDER BY paper_id
                    LIMIT 1
                    """,
                    (reviewer_key,),
                ).fetchone()
            if sample is None:
                raise ReviewsStoreError(f"missing review rows for reviewer {reviewer_key!r}")
            display_reviewer, display_id = sample
            self._conn.execute(
                """
                INSERT INTO reviewer_stats (
                    reviewer_key, reviewer, reviewer_id, total_reviews, agrees_count,
                    different_form_count, conflicts_count, cannot_check_count, overclaim_count,
                    data_checked_count, data_unsupported_count, caught_plant_count,
                    reviews, planted, caught
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (reviewer_key) DO UPDATE SET
                    reviewer = excluded.reviewer,
                    reviewer_id = excluded.reviewer_id,
                    total_reviews = excluded.total_reviews,
                    agrees_count = excluded.agrees_count,
                    different_form_count = excluded.different_form_count,
                    conflicts_count = excluded.conflicts_count,
                    cannot_check_count = excluded.cannot_check_count,
                    overclaim_count = excluded.overclaim_count,
                    data_checked_count = excluded.data_checked_count,
                    data_unsupported_count = excluded.data_unsupported_count,
                    caught_plant_count = excluded.caught_plant_count,
                    reviews = excluded.reviews,
                    planted = excluded.planted,
                    caught = excluded.caught
                """,
                (reviewer_key, display_reviewer, display_id, *new_counts),
            )

    def _apply_tally_deltas(self, tally_deltas: dict[str, list[int]]) -> None:
        for login_key, vec in tally_deltas.items():
            existing = self._conn.execute(
                "SELECT reviews, planted, caught FROM reviewer_tally WHERE login_key = ?",
                (login_key,),
            ).fetchone()
            if existing is None:
                new_counts = list(vec)
            else:
                new_counts = [int(existing[i]) + vec[i] for i in range(3)]
            if any(c < 0 for c in new_counts):
                raise ReviewsStoreError(f"negative reviewer_tally counter for {login_key!r}: {new_counts}")
            if new_counts[0] == 0 and new_counts[1] == 0 and new_counts[2] == 0:
                if existing is not None:
                    self._conn.execute("DELETE FROM reviewer_tally WHERE login_key = ?", (login_key,))
                continue
            sample = self._conn.execute(
                """
                SELECT reviewer
                FROM review_filings
                WHERE login_key = ?
                ORDER BY paper_id, reviewer_key
                LIMIT 1
                """,
                (login_key,),
            ).fetchone()
            if sample is None:
                raise ReviewsStoreError(f"missing review_filings rows for login {login_key!r}")
            self._conn.execute(
                """
                INSERT INTO reviewer_tally (login_key, login, reviews, planted, caught)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (login_key) DO UPDATE SET
                    login = excluded.login,
                    reviews = excluded.reviews,
                    planted = excluded.planted,
                    caught = excluded.caught
                """,
                (login_key, sample[0], *new_counts),
            )

    def apply_batch(
        self,
        review_upserts: Sequence[ReviewRecord | Mapping[str, Any]] = (),
        review_deletes: Sequence[tuple[str, str, str] | Mapping[str, Any]] = (),
        verification_upserts: Sequence[VerificationRecord | Mapping[str, Any]] = (),
        verification_deletes: Sequence[tuple[str, str] | Mapping[str, Any]] = (),
        quest_defs: Sequence[QuestDefinition | Mapping[str, Any]] | None = None,
        *,
        review_filings: Sequence[ReviewFilingRecord | Mapping[str, Any]] = (),
        review_filing_deletes: Sequence[tuple[str, str] | Mapping[str, Any]] = (),
        entered_papers: Sequence[str] = (),
        removed_papers: Sequence[str] = (),
    ) -> ReviewsBatchResult:
        """Apply a batch of review, filing, verification, and quest updates atomically in O(batch) time."""
        t0 = time.perf_counter()

        norm_rev_upserts: list[_NormalizedReview] = []
        seen_rev_upserts: set[tuple[str, str, str]] = set()
        for item in review_upserts:
            rec = _normalize_review(item)
            key = (rec.paper_id, rec.claim_id, rec.reviewer_key)
            if key in seen_rev_upserts:
                raise ReviewsStoreError(f"duplicate review upsert in batch: {key}")
            seen_rev_upserts.add(key)
            norm_rev_upserts.append(rec)

        norm_rev_deletes: list[tuple[str, str, str]] = []
        seen_rev_deletes: set[tuple[str, str, str]] = set()
        for item in review_deletes:
            key = _normalize_review_delete(item)
            if key in seen_rev_deletes:
                raise ReviewsStoreError(f"duplicate review delete in batch: {key}")
            if key in seen_rev_upserts:
                raise ReviewsStoreError(f"conflicting review upsert and delete in batch: {key}")
            seen_rev_deletes.add(key)
            norm_rev_deletes.append(key)

        norm_filings: list[_NormalizedFiling] = []
        seen_filings: set[tuple[str, str]] = set()
        for item in review_filings:
            rec = _normalize_filing(item)
            key = (rec.paper_id, rec.reviewer_key)
            if key in seen_filings:
                raise ReviewsStoreError(f"duplicate review filing in batch: {key}")
            seen_filings.add(key)
            norm_filings.append(rec)

        norm_filing_deletes: list[tuple[str, str]] = []
        seen_filing_deletes: set[tuple[str, str]] = set()
        for item in review_filing_deletes:
            key = _normalize_filing_delete(item)
            if key in seen_filing_deletes:
                raise ReviewsStoreError(f"duplicate review filing delete in batch: {key}")
            if key in seen_filings:
                raise ReviewsStoreError(f"conflicting review filing upsert and delete in batch: {key}")
            seen_filing_deletes.add(key)
            norm_filing_deletes.append(key)

        norm_ver_upserts: list[_NormalizedVerification] = []
        seen_ver_upserts: set[tuple[str, str]] = set()
        for item in verification_upserts:
            rec = _normalize_verification(item)
            key = (rec.paper_id, rec.claim_id)
            if key in seen_ver_upserts:
                raise ReviewsStoreError(f"duplicate verification upsert in batch: {key}")
            seen_ver_upserts.add(key)
            norm_ver_upserts.append(rec)

        norm_ver_deletes: list[tuple[str, str]] = []
        seen_ver_deletes: set[tuple[str, str]] = set()
        for item in verification_deletes:
            key = _normalize_verification_delete(item)
            if key in seen_ver_deletes:
                raise ReviewsStoreError(f"duplicate verification delete in batch: {key}")
            if key in seen_ver_upserts:
                raise ReviewsStoreError(f"conflicting verification upsert and delete in batch: {key}")
            seen_ver_deletes.add(key)
            norm_ver_deletes.append(key)

        norm_entered: list[str] = []
        seen_entered: set[str] = set()
        for pid in entered_papers:
            clean = _clean_id(pid, "entered_paper")
            if clean in seen_entered:
                raise ReviewsStoreError(f"duplicate entered paper in batch: {clean!r}")
            seen_entered.add(clean)
            norm_entered.append(clean)

        norm_removed: list[str] = []
        seen_removed: set[str] = set()
        for pid in removed_papers:
            clean = _clean_id(pid, "removed_paper")
            if clean in seen_removed:
                raise ReviewsStoreError(f"duplicate removed paper in batch: {clean!r}")
            if clean in seen_entered:
                raise ReviewsStoreError(f"conflicting entered and removed paper in batch: {clean!r}")
            seen_removed.add(clean)
            norm_removed.append(clean)

        norm_quests: list[_NormalizedQuest] = []
        seen_quests: set[str] = set()
        if quest_defs is not None:
            for item in quest_defs:
                q = _normalize_quest(item)
                if q.quest_id in seen_quests:
                    raise ReviewsStoreError(f"duplicate quest definition in batch: {q.quest_id!r}")
                seen_quests.add(q.quest_id)
                norm_quests.append(q)

        touched_claims: set[tuple[str, str]] = set()
        touched_papers: set[str] = set()
        touched_review_files: set[tuple[str, str]] = set()
        for rec in norm_rev_upserts:
            touched_claims.add((rec.paper_id, rec.claim_id))
            touched_papers.add(rec.paper_id)
            touched_review_files.add((rec.paper_id, rec.reviewer_key))
        for pid, cid, rk in norm_rev_deletes:
            touched_claims.add((pid, cid))
            touched_papers.add(pid)
            touched_review_files.add((pid, rk))
        for rec in norm_filings:
            touched_papers.add(rec.paper_id)
            touched_review_files.add((rec.paper_id, rec.reviewer_key))
        for pid, rk in norm_filing_deletes:
            touched_papers.add(pid)
            touched_review_files.add((pid, rk))
        for rec in norm_ver_upserts:
            touched_claims.add((rec.paper_id, rec.claim_id))
            touched_papers.add(rec.paper_id)
        for pid, cid in norm_ver_deletes:
            touched_claims.add((pid, cid))
            touched_papers.add(pid)
        touched_papers.update(norm_entered)
        touched_papers.update(norm_removed)

        self._begin()
        try:
            paper_quests: dict[str, list[str]] = {}
            old_completed: dict[str, bool] = {}
            for pid in sorted(touched_papers):
                qids = [
                    r[0]
                    for r in self._conn.execute(
                        "SELECT quest_id FROM quest_members WHERE paper_id = ? ORDER BY quest_id",
                        (pid,),
                    ).fetchall()
                ]
                if qids:
                    paper_quests[pid] = qids
                    old_completed[pid] = self._paper_is_completed(pid)

            reviewer_deltas: dict[str, list[int]] = defaultdict(lambda: [0] * 12)
            tally_deltas: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
            reviews_deleted = 0
            reviews_upserted = 0

            for pid, cid, rk in norm_rev_deletes:
                old = self._conn.execute(
                    """
                    SELECT verdict, overclaim, data_supports, caught_plant
                    FROM paper_reviews
                    WHERE paper_id = ? AND claim_id = ? AND reviewer_key = ?
                    """,
                    (pid, cid, rk),
                ).fetchone()
                if old is not None:
                    _add_vec(reviewer_deltas[rk], _reviewer_delta(old), -1)
                    self._conn.execute(
                        """
                        DELETE FROM paper_reviews
                        WHERE paper_id = ? AND claim_id = ? AND reviewer_key = ?
                        """,
                        (pid, cid, rk),
                    )
                    reviews_deleted += 1

            for rec in norm_rev_upserts:
                old = self._conn.execute(
                    """
                    SELECT verdict, overclaim, data_supports, caught_plant
                    FROM paper_reviews
                    WHERE paper_id = ? AND claim_id = ? AND reviewer_key = ?
                    """,
                    (rec.paper_id, rec.claim_id, rec.reviewer_key),
                ).fetchone()
                if old is not None:
                    _add_vec(reviewer_deltas[rec.reviewer_key], _reviewer_delta(old), -1)
                self._conn.execute(
                    """
                    INSERT INTO paper_reviews (
                        paper_id, claim_id, reviewer_key, reviewer, reviewer_id, claims_key,
                        verdict, overclaim, data_supports, caught_plant, is_current,
                        filing_rank, dispute_rank
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (paper_id, claim_id, reviewer_key) DO UPDATE SET
                        reviewer = excluded.reviewer,
                        reviewer_id = excluded.reviewer_id,
                        claims_key = excluded.claims_key,
                        verdict = excluded.verdict,
                        overclaim = excluded.overclaim,
                        data_supports = excluded.data_supports,
                        caught_plant = excluded.caught_plant,
                        is_current = excluded.is_current,
                        filing_rank = excluded.filing_rank,
                        dispute_rank = excluded.dispute_rank
                    """,
                    (
                        rec.paper_id,
                        rec.claim_id,
                        rec.reviewer_key,
                        rec.reviewer,
                        rec.reviewer_id,
                        rec.claims_key,
                        rec.verdict,
                        rec.overclaim,
                        rec.data_supports,
                        rec.caught_plant,
                        rec.is_current,
                        rec.filing_rank,
                        rec.dispute_rank,
                    ),
                )
                new_tuple = (rec.verdict, rec.overclaim, rec.data_supports, rec.caught_plant)
                _add_vec(reviewer_deltas[rec.reviewer_key], _reviewer_delta(new_tuple), +1)
                reviews_upserted += 1

            # Explicit review filing deletes / upserts take precedence over derived filings.
            for pid, rk in norm_filing_deletes:
                old_f = self._conn.execute(
                    """
                    SELECT login_key, has_plant, caught, earns
                    FROM review_filings
                    WHERE paper_id = ? AND reviewer_key = ?
                    """,
                    (pid, rk),
                ).fetchone()
                if old_f is not None:
                    self._record_filing_delta(
                        reviewer_deltas, tally_deltas, rk, old_f[0], old_f[3], old_f[1], old_f[2], -1
                    )
                    self._conn.execute(
                        "DELETE FROM review_filings WHERE paper_id = ? AND reviewer_key = ?",
                        (pid, rk),
                    )

            for rec in norm_filings:
                old_f = self._conn.execute(
                    """
                    SELECT login_key, has_plant, caught, earns
                    FROM review_filings
                    WHERE paper_id = ? AND reviewer_key = ?
                    """,
                    (rec.paper_id, rec.reviewer_key),
                ).fetchone()
                if old_f is not None:
                    self._record_filing_delta(
                        reviewer_deltas, tally_deltas, rec.reviewer_key,
                        old_f[0], old_f[3], old_f[1], old_f[2], -1,
                    )
                self._conn.execute(
                    """
                    INSERT INTO review_filings (
                        paper_id, reviewer_key, reviewer, reviewer_id, login_key,
                        has_plant, caught, earns, is_explicit
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
                    ON CONFLICT (paper_id, reviewer_key) DO UPDATE SET
                        reviewer = excluded.reviewer,
                        reviewer_id = excluded.reviewer_id,
                        login_key = excluded.login_key,
                        has_plant = excluded.has_plant,
                        caught = excluded.caught,
                        earns = excluded.earns,
                        is_explicit = 1
                    """,
                    (
                        rec.paper_id,
                        rec.reviewer_key,
                        rec.reviewer,
                        rec.reviewer_id,
                        rec.login_key,
                        rec.has_plant,
                        rec.caught,
                        rec.earns,
                    ),
                )
                self._record_filing_delta(
                    reviewer_deltas, tally_deltas, rec.reviewer_key,
                    rec.login_key, rec.earns, rec.has_plant, rec.caught, +1,
                )

            # Sync derived filings for touched review files without an explicit filing row.
            for pid, rk in sorted(touched_review_files):
                if (pid, rk) in seen_filings:
                    continue
                self._sync_derived_filing(pid, rk, reviewer_deltas, tally_deltas)

            self._apply_reviewer_deltas(reviewer_deltas)
            self._apply_tally_deltas(tally_deltas)

            verifications_deleted = 0
            for pid, cid in norm_ver_deletes:
                cur = self._conn.execute(
                    "DELETE FROM paper_verifications WHERE paper_id = ? AND claim_id = ?",
                    (pid, cid),
                )
                verifications_deleted += cur.rowcount

            verifications_upserted = 0
            for rec in norm_ver_upserts:
                self._conn.execute(
                    """
                    INSERT INTO paper_verifications (
                        paper_id, claim_id, base_status, machine_verified, claims_content_sha256, effective_status
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT (paper_id, claim_id) DO UPDATE SET
                        base_status = excluded.base_status,
                        machine_verified = excluded.machine_verified,
                        claims_content_sha256 = excluded.claims_content_sha256,
                        effective_status = excluded.effective_status
                    """,
                    (
                        rec.paper_id,
                        rec.claim_id,
                        rec.base_status,
                        rec.machine_verified,
                        rec.claims_content_sha256,
                        rec.base_status,
                    ),
                )
                verifications_upserted += 1

            for pid in norm_removed:
                self._conn.execute("DELETE FROM entered_papers WHERE paper_id = ?", (pid,))
            for pid in norm_entered:
                self._conn.execute("INSERT OR IGNORE INTO entered_papers (paper_id) VALUES (?)", (pid,))

            disagreement_delta = 0
            for pid, cid in sorted(touched_claims):
                old_d, new_d = self._recompute_claim_disagreement(pid, cid)
                disagreement_delta += new_d - old_d
                self._recompute_claim_verification(pid, cid)

            quest_deltas: dict[str, int] = defaultdict(int)
            for pid, qids in paper_quests.items():
                new_done = self._paper_is_completed(pid)
                delta = int(new_done) - int(old_completed[pid])
                if delta != 0:
                    for qid in qids:
                        if qid not in seen_quests:
                            quest_deltas[qid] += delta

            quests_touched: set[str] = set()
            for qid, delta in quest_deltas.items():
                qrow = self._conn.execute(
                    """
                    SELECT manifest_status, total_members, total_required, entered_papers
                    FROM quest_progress
                    WHERE quest_id = ?
                    """,
                    (qid,),
                ).fetchone()
                if qrow is None:
                    raise ReviewsStoreError(f"missing quest_progress row for {qid!r}")
                manifest_status, total_members, total_required, old_entered = qrow
                new_entered = int(old_entered) + delta
                if new_entered < 0 or new_entered > int(total_members):
                    raise ReviewsStoreError(
                        f"quest {qid!r} entered_papers out of bounds: {new_entered} / {total_members}"
                    )
                completed_papers, progress_status, is_complete = _quest_progress_fields(
                    manifest_status, new_entered, int(total_required)
                )
                self._conn.execute(
                    """
                    UPDATE quest_progress
                    SET entered_papers = ?, completed_papers = ?, progress_status = ?, is_complete = ?
                    WHERE quest_id = ?
                    """,
                    (new_entered, completed_papers, progress_status, is_complete, qid),
                )
                quests_touched.add(qid)

            for quest in norm_quests:
                self._conn.execute("DELETE FROM quest_members WHERE quest_id = ?", (quest.quest_id,))
                self._conn.executemany(
                    "INSERT INTO quest_members (quest_id, paper_id) VALUES (?, ?)",
                    [(quest.quest_id, pid) for pid in quest.paper_ids],
                )
                entered_count = sum(1 for pid in quest.paper_ids if self._paper_is_completed(pid))
                completed_papers, progress_status, is_complete = _quest_progress_fields(
                    quest.manifest_status, entered_count, quest.total_required
                )
                self._conn.execute(
                    """
                    INSERT INTO quest_progress (
                        quest_id, manifest_status, total_members, total_required,
                        entered_papers, completed_papers, progress_status, is_complete
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (quest_id) DO UPDATE SET
                        manifest_status = excluded.manifest_status,
                        total_members = excluded.total_members,
                        total_required = excluded.total_required,
                        entered_papers = excluded.entered_papers,
                        completed_papers = excluded.completed_papers,
                        progress_status = excluded.progress_status,
                        is_complete = excluded.is_complete
                    """,
                    (
                        quest.quest_id,
                        quest.manifest_status,
                        len(quest.paper_ids),
                        quest.total_required,
                        entered_count,
                        completed_papers,
                        progress_status,
                        is_complete,
                    ),
                )
                quests_touched.add(quest.quest_id)

            self._conn.execute("COMMIT")
        except BaseException:
            self._rollback_if_active()
            raise

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return ReviewsBatchResult(
            elapsed_ms=elapsed_ms,
            papers_touched=len(touched_papers),
            reviews_upserted=reviews_upserted,
            reviews_deleted=reviews_deleted,
            verifications_upserted=verifications_upserted,
            verifications_deleted=verifications_deleted,
            reviewers_touched=len(reviewer_deltas),
            claims_recomputed=len(touched_claims),
            quests_touched=len(quests_touched),
            disagreement_delta=disagreement_delta,
        )

    def get_reviewer_stats(self, reviewer_key: str) -> dict[str, Any] | None:
        rk = _clean_id(reviewer_key, "reviewer_key")
        norm = rk if rk.startswith("id:") else rk.casefold()
        row = self._conn.execute(
            """
            SELECT reviewer_key, reviewer, reviewer_id, total_reviews, agrees_count,
                   different_form_count, conflicts_count, cannot_check_count, overclaim_count,
                   data_checked_count, data_unsupported_count, caught_plant_count,
                   reviews, planted, caught
            FROM reviewer_stats
            WHERE reviewer_key = ?
            """,
            (norm,),
        ).fetchone()
        if row is None:
            return None
        cols = (
            "reviewer_key", "reviewer", "reviewer_id", "total_reviews", "agrees_count",
            "different_form_count", "conflicts_count", "cannot_check_count", "overclaim_count",
            "data_checked_count", "data_unsupported_count", "caught_plant_count",
            "reviews", "planted", "caught",
        )
        return dict(zip(cols, row))

    def get_review_tally(self) -> dict[str, dict[str, Any]]:
        """Return per-login review tally matching a4b.reviews.review_tally semantics."""
        rows = self._conn.execute(
            """
            SELECT login_key, login, reviews, planted, caught
            FROM reviewer_tally
            WHERE reviews > 0 OR planted > 0
            ORDER BY login_key
            """
        ).fetchall()
        return {
            r[0]: {"login": r[1], "reviews": r[2], "planted": r[3], "caught": r[4]}
            for r in rows
        }

    def get_quest_progress(self, quest_id: str) -> dict[str, Any] | None:
        qid = _clean_id(quest_id, "quest_id")
        row = self._conn.execute(
            """
            SELECT quest_id, manifest_status, total_members, total_required,
                   entered_papers, completed_papers, progress_status, is_complete
            FROM quest_progress
            WHERE quest_id = ?
            """,
            (qid,),
        ).fetchone()
        if row is None:
            return None
        return {
            "quest_id": row[0],
            "manifest_status": row[1],
            "total_members": row[2],
            "total_required": row[3],
            "entered_papers": row[4],
            "completed_papers": row[5],
            "progress_status": row[6],
            "is_complete": bool(row[7]),
        }

    def get_paper_summary(self, paper_id: str) -> dict[str, Any]:
        pid = _clean_id(paper_id, "paper_id")
        reviews = self._conn.execute(
            """
            SELECT claim_id, reviewer_key, reviewer, reviewer_id, claims_key, verdict,
                   overclaim, data_supports, caught_plant, is_current, filing_rank, dispute_rank
            FROM paper_reviews
            WHERE paper_id = ?
            ORDER BY claim_id, reviewer_key
            """,
            (pid,),
        ).fetchall()
        verifications = self._conn.execute(
            """
            SELECT claim_id, base_status, machine_verified, claims_content_sha256, effective_status
            FROM paper_verifications
            WHERE paper_id = ?
            ORDER BY claim_id
            """,
            (pid,),
        ).fetchall()
        disagreements = self._conn.execute(
            """
            SELECT claim_id, total_reviews, support_reviewers, conflict_reviewers,
                   cannot_check_count, overclaim_count, data_checked_count,
                   data_unsupported_count, reviews_differ, high_conflict_differ
            FROM paper_disagreement_summary
            WHERE paper_id = ?
            ORDER BY claim_id
            """,
            (pid,),
        ).fetchall()
        return {
            "paper_id": pid,
            "is_completed": self._paper_is_completed(pid),
            "reviews": [
                {
                    "claim_id": r[0], "reviewer_key": r[1], "reviewer": r[2], "reviewer_id": r[3],
                    "claims_key": r[4], "verdict": r[5], "overclaim": bool(r[6]),
                    "data_supports": r[7], "caught_plant": bool(r[8]), "is_current": bool(r[9]),
                    "filing_rank": r[10], "dispute_rank": r[11],
                }
                for r in reviews
            ],
            "verifications": [
                {
                    "claim_id": v[0], "base_status": v[1], "machine_verified": bool(v[2]),
                    "claims_content_sha256": v[3], "effective_status": v[4],
                }
                for v in verifications
            ],
            "disagreements": [
                {
                    "claim_id": d[0], "total_reviews": d[1], "support_reviewers": d[2],
                    "conflict_reviewers": d[3], "cannot_check_count": d[4], "overclaim_count": d[5],
                    "data_checked_count": d[6], "data_unsupported_count": d[7],
                    "reviews_differ": bool(d[8]), "high_conflict_differ": bool(d[9]),
                }
                for d in disagreements
            ],
        }

    def disagreed_claims(self) -> list[tuple[str, str]]:
        rows = self._conn.execute(
            """
            SELECT paper_id, claim_id
            FROM paper_disagreement_summary
            WHERE reviews_differ = 1
            ORDER BY paper_id, claim_id
            """
        ).fetchall()
        return [(r[0], r[1]) for r in rows]

    def stats(self) -> dict[str, int]:
        tables = (
            "paper_reviews",
            "review_filings",
            "reviewer_tally",
            "paper_verifications",
            "entered_papers",
            "reviewer_stats",
            "paper_disagreement_summary",
            "quest_members",
            "quest_progress",
        )
        return {
            t: int(self._conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            for t in tables
        }

    def snapshot(self) -> dict[str, list[tuple[Any, ...]]]:
        """Return sorted logical rows across all data tables for equivalence verification."""
        return {
            "paper_reviews": self._conn.execute(
                """
                SELECT paper_id, claim_id, reviewer_key, reviewer, reviewer_id, claims_key,
                       verdict, overclaim, data_supports, caught_plant, is_current,
                       filing_rank, dispute_rank
                FROM paper_reviews
                ORDER BY paper_id, claim_id, reviewer_key
                """
            ).fetchall(),
            "review_filings": self._conn.execute(
                """
                SELECT paper_id, reviewer_key, reviewer, reviewer_id, login_key,
                       has_plant, caught, earns, is_explicit
                FROM review_filings
                ORDER BY paper_id, reviewer_key
                """
            ).fetchall(),
            "reviewer_tally": self._conn.execute(
                """
                SELECT login_key, login, reviews, planted, caught
                FROM reviewer_tally
                ORDER BY login_key
                """
            ).fetchall(),
            "paper_verifications": self._conn.execute(
                """
                SELECT paper_id, claim_id, base_status, machine_verified,
                       claims_content_sha256, effective_status
                FROM paper_verifications
                ORDER BY paper_id, claim_id
                """
            ).fetchall(),
            "entered_papers": self._conn.execute(
                "SELECT paper_id FROM entered_papers ORDER BY paper_id"
            ).fetchall(),
            "reviewer_stats": self._conn.execute(
                """
                SELECT reviewer_key, reviewer, reviewer_id, total_reviews, agrees_count,
                       different_form_count, conflicts_count, cannot_check_count, overclaim_count,
                       data_checked_count, data_unsupported_count, caught_plant_count,
                       reviews, planted, caught
                FROM reviewer_stats
                ORDER BY reviewer_key
                """
            ).fetchall(),
            "paper_disagreement_summary": self._conn.execute(
                """
                SELECT paper_id, claim_id, total_reviews, support_reviewers, conflict_reviewers,
                       cannot_check_count, overclaim_count, data_checked_count,
                       data_unsupported_count, reviews_differ, high_conflict_differ
                FROM paper_disagreement_summary
                ORDER BY paper_id, claim_id
                """
            ).fetchall(),
            "quest_members": self._conn.execute(
                """
                SELECT quest_id, paper_id
                FROM quest_members
                ORDER BY quest_id, paper_id
                """
            ).fetchall(),
            "quest_progress": self._conn.execute(
                """
                SELECT quest_id, manifest_status, total_members, total_required,
                       entered_papers, completed_papers, progress_status, is_complete
                FROM quest_progress
                ORDER BY quest_id
                """
            ).fetchall(),
        }
