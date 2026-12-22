"""Curated finite Missions / Quests manifest loading, validation, and progress summaries."""

from __future__ import annotations

from datetime import date, datetime, timezone
from importlib import resources
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any

import yaml

from a4b._common import read_regular_file
from a4b.contributors import LEADERBOARD_EXCLUDED_CONTRIBUTORS, _normalise_contributor_name
from a4b.schema_v02 import (
    check_uniform_schema_version,
    upgrade_v02_to_v03,
    upgrade_v03_to_v04,
    validate_entry_docs,
)
from a4b.yaml_bounds import BoundedSafeLoader, StrictBoundedSafeLoader

QUESTS_FILE = Path(str(resources.files("a4b").joinpath("quests.yaml")))
QUEST_COMPLETIONS_FILE = Path(str(resources.files("a4b").joinpath("quest_completions.yaml")))
QUESTS_EXPORT_FILE = "quests.json"
QUEST_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$")
QUEST_STATUSES = ("active", "completed", "archived")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_REQUIRED_KEYS = frozenset({"slug", "title", "summary", "pmcids", "proposer", "status"})
_ALLOWED_KEYS = _REQUIRED_KEYS | frozenset({"goal_count", "query", "completed_at", "completed_by"})
_LEDGER_KEYS = frozenset({"completed_at", "completed_by", "goal_count", "pmcids"})
_MAX_LEDGER_BYTES = 4 * 1024 * 1024
_GIT_HISTORY_TIMEOUT_S = 30
_CURRENT_PAPER_VERSIONS = frozenset({"0.2", "0.3", "0.4"})
_VALID_ENTRY_ACCESS_STATUSES = frozenset({"open_access_reuse", "free_to_read_no_reuse", "closed_access"})
_DEMO_PAPER_IDS = frozenset({"PMC0000001"})
_SYMLINK_OID = "__SYMLINK__"
_RAW_GIT_CHANGE_RE = re.compile(r":[0-7]{6} ([0-7]{6}) [0-9a-f]{40,64} ([0-9a-f]{40,64}) ([AMDT])")
_REVIEWER_HANDLE_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_CANONICAL_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CANONICAL_ISO_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:[Zz]|[+-]\d{2}:\d{2})?$"
)
_SCHEMA_VERSION = "0.1"


class QuestError(ValueError):
    """Raised when the quests manifest or a requested quest slug is invalid."""


_StrictQuestYamlLoader = StrictBoundedSafeLoader


def _clean_text(value: object, field: str, slug: str, *, max_len: int) -> str:
    if not isinstance(value, str):
        raise QuestError(f"quest {slug!r} field {field!r} must be text")
    if _CONTROL_RE.search(value):
        raise QuestError(f"quest {slug!r} field {field!r} contains control characters")
    cleaned = " ".join(value.split())
    if not cleaned:
        raise QuestError(f"quest {slug!r} field {field!r} must be non-empty")
    if len(cleaned) > max_len:
        raise QuestError(f"quest {slug!r} field {field!r} exceeds {max_len} characters")
    return cleaned


def _query_syntax_problem(query: str) -> str | None:
    depth, quoted, chars = 0, False, iter(query)
    for ch in chars:
        if ch == "\\":
            if next(chars, None) is None:
                return "ends in a backslash that escapes nothing"
        elif ch == '"':
            quoted = not quoted
        elif ch in "()" and not quoted:
            depth += 1 if ch == "(" else -1
            if depth < 0:
                return "closes a parenthesis it did not open"
    if quoted:
        return "leaves a double quote open"
    if depth:
        return "leaves a parenthesis open"
    return None


def _parse_completed_at(value: object, slug: str) -> tuple[str, date]:
    if isinstance(value, bool):
        raise QuestError(f"quest {slug!r} completed_at must be an ISO date string")
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            utc_dt = value.astimezone(timezone.utc)
            return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), utc_dt.date()
        return value.strftime("%Y-%m-%dT%H:%M:%S"), value.date()
    if isinstance(value, date):
        return value.isoformat(), value
    cleaned = _clean_text(value, "completed_at", slug, max_len=40)
    try:
        if _CANONICAL_ISO_DATE_RE.fullmatch(cleaned):
            return cleaned, date.fromisoformat(cleaned)
        if _CANONICAL_ISO_TIMESTAMP_RE.fullmatch(cleaned):
            iso_val = cleaned[:-1] + "+00:00" if cleaned.endswith(("Z", "z")) else cleaned
            parsed_dt = datetime.fromisoformat(iso_val)
            utc_date = parsed_dt.astimezone(timezone.utc).date() if parsed_dt.tzinfo is not None else parsed_dt.date()
            return cleaned, utc_date
    except ValueError as exc:
        raise QuestError(f"quest {slug!r} completed_at {cleaned!r} is not a valid ISO date/timestamp") from exc
    raise QuestError(f"quest {slug!r} completed_at {cleaned!r} is not a valid ISO date/timestamp")


def _validate_completed_at(value: object, slug: str) -> str:
    return _parse_completed_at(value, slug)[0]


def _completed_at_utc_date(value: object, slug: str) -> date:
    return _parse_completed_at(value, slug)[1]


def _validate_completed_by(
    raw_rows: object,
    slug: str,
    *,
    max_papers: int | None = None,
    excluded_cf: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    if not isinstance(raw_rows, list):
        raise QuestError(f"quest {slug!r} completed_by must be a list")
    cleaned: list[dict[str, Any]] = []
    seen_cf: set[str] = set()
    total_papers = 0
    for idx, row in enumerate(raw_rows):
        if not isinstance(row, dict) or set(row) != {"contributor", "papers", "reviews"}:
            raise QuestError(
                f"quest {slug!r} completed_by[{idx}] must be a mapping with keys ['contributor', 'papers', 'reviews']"
            )
        contrib = _clean_text(row["contributor"], f"completed_by[{idx}].contributor", slug, max_len=80)
        cf = contrib.casefold()
        if cf in excluded_cf:
            raise QuestError(f"quest {slug!r} completed_by[{idx}] cannot list excluded maintainer {contrib!r}")
        if cf in seen_cf:
            raise QuestError(f"quest {slug!r} completed_by has duplicate contributor {contrib!r}")
        seen_cf.add(cf)
        papers = row["papers"]
        reviews = row["reviews"]
        if isinstance(papers, bool) or not isinstance(papers, int) or papers < 0:
            raise QuestError(f"quest {slug!r} completed_by[{idx}].papers must be a non-negative integer")
        if isinstance(reviews, bool) or not isinstance(reviews, int) or reviews < 0:
            raise QuestError(f"quest {slug!r} completed_by[{idx}].reviews must be a non-negative integer")
        if papers + reviews < 1:
            raise QuestError(f"quest {slug!r} completed_by[{idx}] must have papers + reviews >= 1")
        total_papers += papers
        cleaned.append({"contributor": contrib, "papers": papers, "reviews": reviews})
    if max_papers is not None and total_papers > max_papers:
        raise QuestError(
            f"quest {slug!r} completed_by papers sum ({total_papers}) exceeds target count ({max_papers})"
        )
    cleaned.sort(key=lambda row: (-(row["papers"] + row["reviews"]), -row["papers"], row["contributor"].casefold()))
    return cleaned


def _check_no_symlink_ancestors(src: Path, label: str) -> None:
    """Refuse a symlinked parent directory without tripping on symlinked checkout or mount ancestors."""
    for anc in (src.parent,):
        if anc.is_symlink():
            raise QuestError(f"{label} parent directory must not be a symbolic link: {anc.name}")


def _validate_pmcids(raw_pmcids: object, slug: str) -> list[str]:
    if not isinstance(raw_pmcids, list) or not raw_pmcids:
        raise QuestError(f"quest {slug!r} has empty targets: pmcids must be a non-empty list")

    pmcids: list[str] = []
    seen_pmcids: set[str] = set()
    for item in raw_pmcids:
        if not isinstance(item, str) or _CONTROL_RE.search(item):
            raise QuestError(f"quest {slug!r} target PMCID {item!r} must be a PMCID string")
        pmcid = item.strip().upper()
        if not PMCID_RE.fullmatch(pmcid):
            raise QuestError(f"quest {slug!r} invalid target PMCID {item!r}; expected PMC followed by digits")
        if pmcid in seen_pmcids:
            raise QuestError(f"quest {slug!r} has duplicate target PMCID {pmcid}")
        seen_pmcids.add(pmcid)
        pmcids.append(pmcid)
    return pmcids


def _validate_goal_count(raw_goal: object, pmcids: list[str], slug: str) -> int:
    if raw_goal is None:
        return len(pmcids)
    else:
        if isinstance(raw_goal, bool) or not isinstance(raw_goal, int) or raw_goal < 1:
            raise QuestError(f"quest {slug!r} goal_count must be a positive integer, got {raw_goal!r}")
        if raw_goal > len(pmcids):
            raise QuestError(
                f"quest {slug!r} goal_count ({raw_goal}) cannot exceed target count ({len(pmcids)})"
            )
        return raw_goal


def _validate_quest_entry(raw: object, idx: int, seen_slugs: set[str]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise QuestError(f"quests[{idx}] must be a mapping")

    missing = sorted(_REQUIRED_KEYS - set(raw))
    if missing:
        raise QuestError(f"quests[{idx}] missing required fields: {missing}")

    unknown = sorted(set(raw) - _ALLOWED_KEYS)
    if unknown:
        raise QuestError(f"quests[{idx}] has unknown fields: {unknown}")

    raw_slug = raw["slug"]
    if not isinstance(raw_slug, str) or not QUEST_SLUG_RE.fullmatch(raw_slug):
        raise QuestError(
            f"quests[{idx}] slug {raw_slug!r} must match {QUEST_SLUG_RE.pattern}"
        )
    slug_cf = raw_slug.casefold()
    if slug_cf in seen_slugs:
        raise QuestError(f"duplicate quest slug: {raw_slug!r}")
    seen_slugs.add(slug_cf)

    title = _clean_text(raw["title"], "title", raw_slug, max_len=160)
    summary = _clean_text(raw["summary"], "summary", raw_slug, max_len=600)
    proposer = _clean_text(raw["proposer"], "proposer", raw_slug, max_len=80)
    if "@" in proposer or "/" in proposer or "\\" in proposer:
        raise QuestError(f"quest {raw_slug!r} proposer must be a handle or name, not an email or path")

    status = raw["status"]
    if not isinstance(status, str) or status not in QUEST_STATUSES:
        raise QuestError(
            f"quest {raw_slug!r} status {status!r} must be one of {list(QUEST_STATUSES)}"
        )

    pmcids = _validate_pmcids(raw["pmcids"], raw_slug)
    goal_count = _validate_goal_count(raw.get("goal_count"), pmcids, raw_slug)

    out: dict[str, Any] = {
        "slug": raw_slug,
        "title": title,
        "summary": summary,
        "pmcids": pmcids,
        "goal_count": goal_count,
        "proposer": proposer,
        "status": status,
    }

    if raw.get("query") is not None:
        query = _clean_text(raw["query"], "query", raw_slug, max_len=500)
        if problem := _query_syntax_problem(query):
            raise QuestError(f"quest {raw_slug!r} query {problem}")
        out["query"] = query

    has_at = "completed_at" in raw
    has_by = "completed_by" in raw
    excl_cf = frozenset(h.casefold() for h in LEADERBOARD_EXCLUDED_CONTRIBUTORS)
    if status == "completed":
        if raw.get("completed_at") is None or raw.get("completed_by") is None:
            raise QuestError(
                f"quest {raw_slug!r} with status 'completed' must include frozen completed_at and completed_by"
            )
        out["completed_at"] = _validate_completed_at(raw["completed_at"], raw_slug)
        out["completed_by"] = _validate_completed_by(
            raw["completed_by"], raw_slug, max_papers=len(pmcids), excluded_cf=excl_cf
        )
    elif status == "active":
        if has_at or has_by:
            raise QuestError(f"quest {raw_slug!r} with status 'active' must not carry completed_at or completed_by")
    elif has_at or has_by:
        if raw.get("completed_at") is None or raw.get("completed_by") is None:
            raise QuestError(
                f"quest {raw_slug!r} frozen completion requires both completed_at and completed_by"
            )
        out["completed_at"] = _validate_completed_at(raw["completed_at"], raw_slug)
        out["completed_by"] = _validate_completed_by(
            raw["completed_by"], raw_slug, max_papers=len(pmcids), excluded_cf=excl_cf
        )

    return out


def _validate_completion_record(
    slug: object,
    raw: object,
    *,
    seen_slugs: set[str],
    excluded_cf: frozenset[str],
) -> tuple[str, dict[str, Any]]:
    if not isinstance(slug, str) or not QUEST_SLUG_RE.fullmatch(slug):
        raise QuestError(f"quest completions key {slug!r} must match {QUEST_SLUG_RE.pattern}")
    slug_cf = slug.casefold()
    if slug_cf in seen_slugs:
        raise QuestError(f"duplicate quest completion slug: {slug!r}")
    seen_slugs.add(slug_cf)

    if not isinstance(raw, dict):
        raise QuestError(f"quest completion {slug!r} must be a mapping")
    missing = sorted(_LEDGER_KEYS - set(raw))
    if missing:
        raise QuestError(f"quest completion {slug!r} missing required fields: {missing}")
    unknown = sorted(set(raw) - _LEDGER_KEYS)
    if unknown:
        raise QuestError(f"quest completion {slug!r} has unknown fields: {unknown}")

    pmcids = _validate_pmcids(raw["pmcids"], slug)
    if raw["goal_count"] is None:
        raise QuestError(f"quest completion {slug!r} goal_count must be a positive integer, got None")
    goal_count = _validate_goal_count(raw["goal_count"], pmcids, slug)
    completed_at = _validate_completed_at(raw["completed_at"], slug)
    completed_by = _validate_completed_by(
        raw["completed_by"], slug, max_papers=len(pmcids), excluded_cf=excluded_cf
    )
    return slug, {
        "completed_at": completed_at,
        "goal_count": goal_count,
        "pmcids": pmcids,
        "completed_by": completed_by,
    }


def _validate_completions_map(raw_map: object, *, excluded_cf: frozenset[str]) -> dict[str, dict[str, Any]]:
    if not isinstance(raw_map, dict):
        raise QuestError("quest completions ledger must be a mapping keyed by quest slug")
    seen_slugs: set[str] = set()
    validated: dict[str, dict[str, Any]] = {}
    for raw_slug, raw_rec in raw_map.items():
        slug, rec = _validate_completion_record(
            raw_slug, raw_rec, seen_slugs=seen_slugs, excluded_cf=excluded_cf
        )
        validated[slug] = rec
    return validated


def _check_ledger_path(ledger_path: Path) -> None:
    if ledger_path.is_symlink():
        raise QuestError(f"quest completions ledger must not be a symbolic link: {ledger_path.name}")
    _check_no_symlink_ancestors(ledger_path, "quest completions ledger")


def _parse_quest_completions_text(raw_text: str, label: str) -> dict[str, dict[str, Any]]:
    try:
        data = yaml.load(raw_text, Loader=_StrictQuestYamlLoader)
    except yaml.YAMLError as exc:
        raise QuestError(f"{label} is not valid YAML: {exc}") from exc
    excl_cf = frozenset(h.casefold() for h in LEADERBOARD_EXCLUDED_CONTRIBUTORS)
    return _validate_completions_map(data, excluded_cf=excl_cf)


def load_quest_completions(path: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """Load and strictly validate frozen quest completions from ``path``."""
    ledger_path = Path(QUEST_COMPLETIONS_FILE if path is None else path)
    _check_ledger_path(ledger_path)
    if not ledger_path.exists():
        raise QuestError(f"quest completions ledger not found: {ledger_path.name}")
    try:
        raw_text = read_regular_file(
            ledger_path,
            max_bytes=_MAX_LEDGER_BYTES,
            label=ledger_path.name,
            symlink_error=lambda: QuestError(
                f"quest completions ledger must not be a symbolic link: {ledger_path.name}"
            ),
            non_regular_error=lambda _st: QuestError(f"{ledger_path.name} is not a regular file"),
            size_error=lambda _sz: QuestError(f"{ledger_path.name} exceeds {_MAX_LEDGER_BYTES} bytes"),
        ).decode("utf-8")
    except QuestError:
        raise
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise QuestError(f"{ledger_path.name} is not readable UTF-8 text: {exc}") from exc
    return _parse_quest_completions_text(raw_text, ledger_path.name)


def _parse_quests_text(raw_text: str, label: str) -> list[dict[str, Any]]:
    try:
        data = yaml.load(raw_text, Loader=_StrictQuestYamlLoader)
    except yaml.YAMLError as exc:
        raise QuestError(f"{label} is not valid YAML: {exc}") from exc

    if not isinstance(data, dict) or set(data) != {"quests"} or not isinstance(data["quests"], list) or not data["quests"]:
        raise QuestError(f"{label} must hold one key, `quests`, mapping to a non-empty list of quests")

    seen_slugs: set[str] = set()
    return [_validate_quest_entry(entry, idx, seen_slugs) for idx, entry in enumerate(data["quests"])]


def load_quests(path: str | Path | None = None) -> list[dict[str, Any]]:
    """Load and validate quests from ``path``; raise QuestError on any schema or file error."""
    src = Path(QUESTS_FILE if path is None else path)
    if src.is_symlink():
        raise QuestError(f"quests manifest must not be a symbolic link: {src.name}")
    _check_no_symlink_ancestors(src, "quests manifest")
    if not src.is_file():
        raise QuestError(f"quests manifest not found: {src.name}")
    try:
        raw_text = src.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise QuestError(f"{src.name} is not readable UTF-8 text: {exc}") from exc
    return _parse_quests_text(raw_text, src.name)


def load_quests_by_slug(path: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """Return validated quests keyed by slug."""
    return {q["slug"]: q for q in load_quests(path)}


def get_quest(slug: str, path: str | Path | None = None) -> dict[str, Any]:
    """Return one validated quest by slug, or raise QuestError naming known slugs."""
    if not isinstance(slug, str) or not slug.strip():
        raise QuestError("quest slug must be a non-empty string")
    by_slug = load_quests_by_slug(path)
    if slug not in by_slug:
        raise QuestError(f"unknown quest {slug!r}; known quests: {sorted(by_slug)}")
    return by_slug[slug]


def _evaluate_quests(
    quests: list[dict[str, Any]],
    *,
    papers_by_id: dict[str, dict[str, Any]],
    reviews_by_paper: dict[str, dict[str, Any]] | None = None,
    excluded_contributors: frozenset[str] | set[str] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate quest target progress and contributor walls without mutating ``quests``."""
    evaluated: list[dict[str, Any]] = []
    reviews_map = reviews_by_paper or {}
    excl_src = LEADERBOARD_EXCLUDED_CONTRIBUTORS if excluded_contributors is None else excluded_contributors
    excl_cf = frozenset(h.casefold() for h in excl_src)

    for quest in quests:
        manifest_status = quest["status"]
        raw_goal = quest.get("goal_count")
        if raw_goal is not None and (
            isinstance(raw_goal, bool) or not isinstance(raw_goal, int) or raw_goal < 1 or raw_goal > len(quest["pmcids"])
        ):
            raise QuestError(f"quest {quest['slug']!r} has invalid goal_count {raw_goal!r}")
        frozen_at: str | None = None
        frozen_by: list[dict[str, Any]] | None = None
        if manifest_status == "completed":
            if quest.get("completed_at") is None or quest.get("completed_by") is None:
                raise QuestError(
                    f"quest {quest['slug']!r} with status 'completed' requires frozen completed_at and completed_by"
                )
            frozen_at = _validate_completed_at(quest["completed_at"], quest["slug"])
            frozen_by = _validate_completed_by(
                quest["completed_by"], quest["slug"], max_papers=len(quest["pmcids"])
            )
        elif quest.get("completed_at") is not None or quest.get("completed_by") is not None:
            if manifest_status != "archived" or quest.get("completed_at") is None or quest.get("completed_by") is None:
                raise QuestError(f"quest {quest['slug']!r} has invalid frozen completion fields for status {manifest_status!r}")
            frozen_at = _validate_completed_at(quest["completed_at"], quest["slug"])
            frozen_by = _validate_completed_by(
                quest["completed_by"], quest["slug"], max_papers=len(quest["pmcids"])
            )

        targets: list[dict[str, Any]] = []
        entered_count = 0
        contrib_buckets: dict[str, dict[str, Any]] = {}

        def _bucket(handle: str) -> dict[str, Any]:
            cf = handle.casefold()
            return contrib_buckets.setdefault(cf, {"contributor": handle, "papers": 0, "reviews": 0})

        for pmcid in quest["pmcids"]:
            rec = papers_by_id.get(pmcid)
            default_url = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
            if rec is None:
                targets.append(
                    {
                        "pmcid": pmcid,
                        "status": "open",
                        "title": None,
                        "url": default_url,
                        "entry_rel": None,
                        "contributor": None,
                        "reviewers": [],
                    }
                )
                continue

            entered_count += 1
            raw_contrib = rec.get("contributor")
            contrib = raw_contrib.strip() if isinstance(raw_contrib, str) and raw_contrib.strip() else None
            if contrib is not None and contrib.casefold() not in excl_cf:
                _bucket(contrib)["papers"] += 1

            raw_revs = (reviews_map.get(pmcid) or {}).get("reviews") or []
            seen_rev_cf: set[str] = set()
            reviewers: list[str] = []
            for rev_row in raw_revs:
                if not isinstance(rev_row, dict):
                    raise QuestError(f"quest {quest['slug']!r} target {pmcid} has non-mapping review row")
                rname = rev_row.get("reviewer")
                if isinstance(rname, str) and rname.strip():
                    clean_rev = rname.strip()
                    rcf = clean_rev.casefold()
                    if rcf not in seen_rev_cf:
                        seen_rev_cf.add(rcf)
                        reviewers.append(clean_rev)
                        if rcf in excl_cf:
                            continue
                        _bucket(clean_rev)["reviews"] += 1

            raw_title = rec.get("title")
            if raw_title is not None and not isinstance(raw_title, str):
                raise QuestError(f"quest {quest['slug']!r} target {pmcid} title must be a string or null")
            clean_title = (
                " ".join(raw_title.split())
                if isinstance(raw_title, str) and raw_title.strip()
                else "untitled paper"
            )
            raw_url = rec.get("url")
            if raw_url is None:
                url = default_url
            elif isinstance(raw_url, str) and raw_url.startswith("https://"):
                url = raw_url
            else:
                raise QuestError(f"quest {quest['slug']!r} target {pmcid} has invalid url {raw_url!r}")
            entry_rel = rec.get("entry_rel") if isinstance(rec.get("entry_rel"), str) else None
            targets.append(
                {
                    "pmcid": pmcid,
                    "status": "entered",
                    "title": clean_title,
                    "url": url,
                    "entry_rel": entry_rel,
                    "contributor": contrib,
                    "reviewers": reviewers,
                }
            )

        total = int(len(quest["pmcids"]) if raw_goal is None else raw_goal)
        completed = min(entered_count, total)
        if manifest_status == "archived":
            eff_status = "archived"
        elif manifest_status == "completed" or entered_count >= total:
            eff_status = "completed"
        else:
            eff_status = "active"

        wall_rows = sorted(
            contrib_buckets.values(),
            key=lambda row: (-(row["papers"] + row["reviews"]), -row["papers"], row["contributor"].casefold()),
        )
        evaluated.append(
            {
                "quest": quest,
                "manifest_status": manifest_status,
                "progress_status": eff_status,
                "completed": completed,
                "total": total,
                "entered_count": entered_count,
                "targets": targets,
                "wall_rows": wall_rows,
                "manifest_frozen_at": frozen_at,
                "manifest_frozen_by": frozen_by,
            }
        )
    return evaluated


def _leading_comment_header(ledger_path: Path) -> str:
    if not ledger_path.is_file() or ledger_path.is_symlink():
        return ""
    try:
        lines = ledger_path.read_text(encoding="utf-8").splitlines(keepends=True)
    except (OSError, UnicodeDecodeError):
        return ""
    header: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            header.append(line)
        else:
            break
    return "".join(header) if any(line.strip().startswith("#") for line in header) else ""


def _write_ledger_atomic(ledger_path: Path, doc: dict[str, dict[str, Any]]) -> None:
    _check_ledger_path(ledger_path)
    header = _leading_comment_header(ledger_path)
    payload = header + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{ledger_path.name}.", suffix=".tmp", dir=ledger_path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, ledger_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _has_git_entry(path: Path) -> bool:
    where = Path(path).resolve()
    try:
        root_dev = where.stat().st_dev
    except OSError:
        return False
    for p in [where, *where.parents]:
        try:
            if p.stat().st_dev != root_dev:
                break
        except OSError:
            break
        if (p / ".git").exists() or (p / ".git").is_symlink():
            return True
    return False


def _git_stdout(where: Path, *args: str) -> bytes | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(where), *args],
            capture_output=True,
            timeout=_GIT_HISTORY_TIMEOUT_S,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise QuestError(f"{where}: git {args[0]} failed ({type(exc).__name__}: {exc})") from exc
    if res.returncode != 0:
        if b"not a git repository" in res.stderr and not _has_git_entry(where):
            return None
        detail = res.stderr.decode("utf-8", "replace").strip()[:300]
        raise QuestError(f"{where}: git {args[0]} failed: {detail}")
    return res.stdout


def _git_cat_file_batch(where: Path, oids: list[str]) -> dict[str, bytes]:
    if not oids:
        return {}
    try:
        proc = subprocess.run(
            ["git", "-C", str(where), "cat-file", "--batch"],
            input="".join(f"{oid}\n" for oid in oids).encode("ascii"),
            capture_output=True,
            timeout=_GIT_HISTORY_TIMEOUT_S,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise QuestError(f"{where}: git cat-file failed ({type(exc).__name__}: {exc})") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()[:300]
        raise QuestError(f"{where}: git cat-file failed: {detail}")
    out = proc.stdout
    blobs: dict[str, bytes] = {}
    pos = 0
    for oid in oids:
        nl = out.find(b"\n", pos)
        if nl < 0:
            raise QuestError(f"{where}: truncated git cat-file header for {oid}")
        header = out[pos:nl].decode("ascii", "replace")
        pos = nl + 1
        if header.endswith(" missing"):
            continue
        parts = header.split()
        if len(parts) < 3 or parts[1] != "blob":
            raise QuestError(f"{where}: unexpected git cat-file header {header!r}")
        size = int(parts[2])
        if size <= _MAX_LEDGER_BYTES:
            blobs[oid] = out[pos : pos + size]
        pos += size + 1  # trailing newline after blob payload
    return blobs


def is_entered_paper_doc(paper_doc: Any, *, expected_pmcid: str | None = None) -> bool:
    """Shared predicate for whether a v0.2-0.4 paper.yaml counts as entered for quests."""
    if not isinstance(paper_doc, dict):
        return False
    pid = paper_doc.get("paper_id")
    if not isinstance(pid, str) or not pid.strip():
        return False
    clean_pid = pid.strip()
    if expected_pmcid is not None and clean_pid != expected_pmcid:
        return False
    if pid in _DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
        return False
    if str(paper_doc.get("schema_version") or "") not in _CURRENT_PAPER_VERSIONS:
        return False
    return paper_doc.get("access_status") in _VALID_ENTRY_ACCESS_STATUSES


def _parse_git_yaml_blob(raw: bytes | None) -> dict[str, Any] | None:
    if raw is None or len(raw) > _MAX_LEDGER_BYTES:
        return None
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=BoundedSafeLoader)
    except (UnicodeDecodeError, yaml.YAMLError, ValueError, RecursionError):
        return None
    return doc if isinstance(doc, dict) else None


def _cached_git_yaml_blob(
    oid: str | None,
    blobs: dict[str, bytes],
    yaml_cache: dict[str, dict[str, Any] | None],
) -> dict[str, Any] | None:
    if not oid or oid == _SYMLINK_OID:
        return None
    if oid not in yaml_cache:
        yaml_cache[oid] = _parse_git_yaml_blob(blobs.get(oid))
    return yaml_cache[oid]


def _validate_git_entry_docs(
    folder_state: dict[str, Any],
    pmcid: str,
    blobs: dict[str, bytes],
    *,
    yaml_cache: dict[str, dict[str, Any] | None],
    entry_cache: dict[tuple[str, str, str, str | None, str], tuple[bool, str | None]],
    repo_root: Path | None,
    reg: Any,
) -> tuple[bool, str | None]:
    paper_oid = folder_state.get("paper")
    experiments_oid = folder_state.get("experiments")
    claims_oid = folder_state.get("claims")
    links_oid = folder_state.get("links")
    if (
        not paper_oid
        or not experiments_oid
        or not claims_oid
        or paper_oid == _SYMLINK_OID
        or experiments_oid == _SYMLINK_OID
        or claims_oid == _SYMLINK_OID
        or links_oid == _SYMLINK_OID
    ):
        return False, None
    cache_key = (paper_oid, experiments_oid, claims_oid, links_oid, pmcid)
    cached = entry_cache.get(cache_key)
    if cached is not None:
        return cached

    paper_doc = _cached_git_yaml_blob(paper_oid, blobs, yaml_cache)
    experiments_doc = _cached_git_yaml_blob(experiments_oid, blobs, yaml_cache)
    claims_doc = _cached_git_yaml_blob(claims_oid, blobs, yaml_cache)
    links_doc = _cached_git_yaml_blob(links_oid, blobs, yaml_cache) if links_oid is not None else None
    if (
        not is_entered_paper_doc(paper_doc, expected_pmcid=pmcid)
        or experiments_doc is None
        or claims_doc is None
        or (links_oid is not None and links_doc is None)
    ):
        result: tuple[bool, str | None] = (False, None)
        entry_cache[cache_key] = result
        return result

    docs: dict[str, Any] = {"paper": paper_doc, "experiments": experiments_doc, "claims": claims_doc}
    if links_doc is not None:
        docs["links"] = links_doc
    if check_uniform_schema_version(docs):
        result = (False, None)
        entry_cache[cache_key] = result
        return result

    orig_version = paper_doc.get("schema_version")
    if orig_version == "0.2":
        docs = upgrade_v02_to_v03(docs)
    if isinstance(docs.get("paper"), dict) and docs["paper"].get("schema_version") == "0.3":
        docs = upgrade_v03_to_v04(docs)
    if validate_entry_docs(docs, repo_root, reg=reg):
        result = (False, None)
        entry_cache[cache_key] = result
        return result

    prov = docs["paper"].get("provenance")
    raw_contrib = prov.get("contributor") if isinstance(prov, dict) else None
    try:
        contrib = _normalise_contributor_name(raw_contrib, pmcid)
    except ValueError:
        result = (False, None)
        entry_cache[cache_key] = result
        return result

    result = (True, contrib)
    entry_cache[cache_key] = result
    return result


def _git_review_from_blob(
    rev_name: str,
    rev_oid: str,
    pmcid: str,
    blobs: dict[str, bytes],
    *,
    yaml_cache: dict[str, dict[str, Any] | None],
    review_cache: dict[tuple[str, str, str], str | None],
) -> str | None:
    cache_key = (rev_name, rev_oid, pmcid)
    if cache_key in review_cache:
        return review_cache[cache_key]
    rdoc = _cached_git_yaml_blob(rev_oid, blobs, yaml_cache)
    validated_rev: str | None = None
    if rdoc is not None and rdoc.get("paper_id") == pmcid and isinstance(rdoc.get("verdicts"), list):
        rprov = rdoc.get("provenance")
        raw_rev = rprov.get("reviewer") if isinstance(rprov, dict) else None
        if isinstance(raw_rev, str) and raw_rev.strip():
            clean_rev = raw_rev.strip()
            if not _REVIEWER_HANDLE_RE.fullmatch(clean_rev) or rev_name != clean_rev.lower() + ".yaml":
                validated_rev = None
            else:
                validated_rev = clean_rev
    review_cache[cache_key] = validated_rev
    return validated_rev


def _git_entry_from_state(
    folder_state: dict[str, Any],
    pmcid: str,
    blobs: dict[str, bytes],
    *,
    yaml_cache: dict[str, dict[str, Any] | None] | None = None,
    entry_cache: dict[tuple[str, str, str, str | None, str], tuple[bool, str | None]] | None = None,
    review_cache: dict[tuple[str, str, str], str | None] | None = None,
    repo_root: Path | None = None,
    reg: Any = None,
) -> tuple[str | None, list[str]] | None:
    ycache = {} if yaml_cache is None else yaml_cache
    ecache = {} if entry_cache is None else entry_cache
    rcache = {} if review_cache is None else review_cache
    valid, contrib = _validate_git_entry_docs(
        folder_state,
        pmcid,
        blobs,
        yaml_cache=ycache,
        entry_cache=ecache,
        repo_root=repo_root,
        reg=reg,
    )
    if not valid:
        return None

    reviewers: list[str] = []
    seen_rev_cf: set[str] = set()
    contrib_cf = contrib.casefold() if contrib is not None else None
    for rev_name, rev_oid in sorted(folder_state.get("reviews", {}).items()):
        clean_rev = _git_review_from_blob(
            rev_name,
            rev_oid,
            pmcid,
            blobs,
            yaml_cache=ycache,
            review_cache=rcache,
        )
        if clean_rev is None:
            continue
        rcf = clean_rev.casefold()
        if contrib_cf is not None and rcf == contrib_cf:
            continue
        if rcf not in seen_rev_cf:
            seen_rev_cf.add(rcf)
            reviewers.append(clean_rev)
    return contrib, reviewers


def _build_git_wall_rows(
    quest: dict[str, Any],
    entered_by_pmcid: dict[str, tuple[str | None, list[str]]],
    excl_cf: frozenset[str],
) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}

    def _bucket(handle: str) -> dict[str, Any]:
        return buckets.setdefault(handle.casefold(), {"contributor": handle, "papers": 0, "reviews": 0})

    for pmcid in quest["pmcids"]:
        hit = entered_by_pmcid.get(pmcid)
        if hit is None:
            continue
        contrib, reviewers = hit
        if contrib is not None and contrib.casefold() not in excl_cf:
            _bucket(contrib)["papers"] += 1
        for rev in reviewers:
            if rev.casefold() not in excl_cf:
                _bucket(rev)["reviews"] += 1
    return sorted(
        buckets.values(),
        key=lambda row: (-(row["papers"] + row["reviews"]), -row["papers"], row["contributor"].casefold()),
    )


def _git_papers_tree_problem(
    papers_path: Path,
    prefix: str,
    toplevel: str,
    *,
    expected_root: Path | None = None,
) -> str | None:
    if not toplevel:
        return f"{papers_path}: git rev-parse --show-toplevel returned empty path"
    tl_resolved = Path(toplevel).resolve()
    if expected_root is not None:
        root_tl_raw = _git_stdout(expected_root, "rev-parse", "--show-toplevel")
        if root_tl_raw is None:
            return f"{expected_root}: not a git repository"
        root_tl = Path(root_tl_raw.decode("utf-8", "replace").strip()).resolve()
        if tl_resolved != root_tl:
            return f"{papers_path}: papers directory belongs to git repository {tl_resolved}, expected {root_tl}"
    cur = papers_path
    while True:
        if cur.is_symlink():
            return f"{papers_path}: papers directory must not be or traverse a symbolic link ({cur.name})"
        if cur.resolve() == tl_resolved:
            break
        parent = cur.parent
        if parent == cur:
            return f"{papers_path}: papers directory resolves outside git repository {tl_resolved}"
        cur = parent
    rel_prefix = prefix.rstrip("/")
    expected = tl_resolved / rel_prefix if rel_prefix else tl_resolved
    if papers_path.resolve() != expected:
        return f"{papers_path}: papers directory resolves to {papers_path.resolve()}, expected {expected}"
    return None


def _inspect_git_papers_dir(
    papers_path: Path,
    *,
    expected_root: Path | None = None,
) -> tuple[str | None, str | None, str]:
    if papers_path.is_symlink():
        return f"{papers_path}: papers directory must not be a symbolic link", None, ""
    if not papers_path.is_dir():
        return f"{papers_path}: papers directory not found", None, ""
    info = _git_stdout(papers_path, "rev-parse", "--is-shallow-repository", "--show-prefix", "--show-toplevel")
    if info is None:
        return None, None, ""
    lines = info.decode("utf-8", "replace").splitlines()
    shallow = lines[0] if lines else ""
    prefix = lines[1] if len(lines) > 1 else ""
    toplevel = lines[2] if len(lines) > 2 else ""
    if shallow not in ("true", "false"):
        return f"{papers_path}: unexpected git shallow-repository status {shallow!r}", None, ""
    if problem := _git_papers_tree_problem(papers_path, prefix, toplevel, expected_root=expected_root):
        return problem, None, ""
    return None, shallow, prefix


def _git_history_problem(papers_path: Path, *, expected_root: Path | None = None) -> str | None:
    problem, shallow, _ = _inspect_git_papers_dir(papers_path, expected_root=expected_root)
    if problem is not None:
        return problem
    if shallow is None:
        return f"{papers_path}: full git history is required to freeze quest(s) at goal, but no git repository was found"
    if shallow == "true":
        return (
            f"{papers_path}: shallow git clone cannot derive quest completion snapshots; "
            "re-clone with full history (fetch-depth: 0)"
        )
    try:
        head_check = subprocess.run(
            ["git", "-C", str(papers_path), "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            timeout=_GIT_HISTORY_TIMEOUT_S,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{papers_path}: git rev-parse HEAD failed ({type(exc).__name__}: {exc})"
    if head_check.returncode != 0:
        return f"{papers_path}: git repository has no HEAD commit to derive quest completion snapshots"
    return None


def _ensure_git_history_for_at_goal_candidates(
    quests: list[dict[str, Any]],
    papers_root: str | Path,
    *,
    papers_by_id: dict[str, dict[str, Any]],
    excluded_slugs: set[str] | frozenset[str],
) -> None:
    at_goal_slugs: list[str] = []
    for quest in quests:
        slug = quest["slug"]
        if quest.get("status") != "active" or slug in excluded_slugs:
            continue
        raw_goal = quest.get("goal_count")
        goal = len(quest["pmcids"]) if raw_goal is None else int(raw_goal)
        entered_count = sum(1 for pmcid in quest["pmcids"] if pmcid in papers_by_id)
        if entered_count >= goal:
            at_goal_slugs.append(slug)
    if not at_goal_slugs:
        return
    if problem := _git_history_problem(Path(papers_root)):
        raise QuestError(f"{problem} (at-goal quest(s): {at_goal_slugs})")


def derive_quest_completions_from_git(
    quests: list[dict[str, Any]],
    papers_root: str | Path,
    *,
    excluded_contributors: frozenset[str] | set[str] | None = None,
    existing_slugs: set[str] | frozenset[str] = frozenset(),
    reg: Any = None,
    repo_root: str | Path | None = None,
    rev: str = "HEAD",
    cache_dir: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Derive completion snapshots from the earliest commit on ``rev``'s first-parent line reaching goal_count.

    Snapshots derived only in memory remain sensitive to history rewrites or manifest edits until persisted
    into ``quest_completions.yaml`` via ``a4b freeze-quests``.
    """
    if not isinstance(rev, str) or not rev or rev.startswith("-"):
        raise QuestError(f"invalid git revision {rev!r}")
    papers_path = Path(papers_root)
    if papers_path.is_symlink():
        raise QuestError(f"{papers_path}: papers directory must not be a symbolic link")
    candidates = [q for q in quests if q.get("status") == "active" and q["slug"] not in existing_slugs]
    if not candidates and rev == "HEAD":
        return {}
    problem, shallow, prefix = _inspect_git_papers_dir(papers_path)
    if problem is not None:
        if rev == "HEAD" and not papers_path.is_dir():
            return {}
        raise QuestError(problem)
    if shallow is None:
        if rev != "HEAD":
            raise QuestError(f"{papers_path}: not a git repository for git revision {rev!r}")
        return {}
    if shallow == "true":
        if rev != "HEAD":
            raise QuestError(
                f"{papers_path}: shallow git clone cannot derive quest completion snapshots for git revision {rev!r}"
            )
        return {}
    try:
        cur_head = _resolve_git_commit(papers_path, rev)
    except QuestError:
        if rev != "HEAD":
            raise
        return {}
    if not candidates:
        return {}

    q_cache_key: str | None = None
    if cache_dir is not None and rev == "HEAD":
        import hashlib as _hashlib
        import json as _json
        from a4b._build_cache import BuildCache, git_first_commits_env_digest

        git_env_digest = git_first_commits_env_digest()
        excl_sorted = sorted(h.casefold() for h in (excluded_contributors or ()))
        cand_sig = _json.dumps(
            {
                "cands": candidates,
                "existing": sorted(existing_slugs),
                "excl": excl_sorted,
                "reg": str(getattr(reg, "v1_snapshot_sha256", "") or ""),
                "prefix": prefix or "",
                "env": git_env_digest,
                "v": "quests-git-v2",
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        q_cache_key = "quests:" + _hashlib.sha256(cand_sig.encode("utf-8")).hexdigest()
        target_pmcids_chk = {pmcid for q in candidates for pmcid in q["pmcids"]}
        with BuildCache(cache_dir) as bc:
            bc.ensure_namespace_digest("git_first_commits", git_env_digest)
            cached = bc.get_json("git_first_commits", q_cache_key)
            if isinstance(cached, dict) and isinstance(cached.get("head"), str) and isinstance(cached.get("derived"), dict):
                old_head = cached["head"]
                if old_head == cur_head:
                    return cached["derived"]
                anc = subprocess.run(
                    ["git", "-C", str(papers_path), "merge-base", "--is-ancestor", old_head, cur_head],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                if anc.returncode == 0:
                    diff_out = subprocess.run(
                        ["git", "-C", str(papers_path), "diff", "--name-only", old_head, cur_head, "--", "."],
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    if diff_out.returncode == 0:
                        touched = False
                        for line in diff_out.stdout.splitlines():
                            if any(seg in target_pmcids_chk for seg in line.split("/")):
                                touched = True
                                break
                        if not touched:
                            bc.put_json("git_first_commits", q_cache_key, {"head": cur_head, "derived": cached["derived"]})
                            return cached["derived"]

    log_out = _git_stdout(
        papers_path,
        "log",
        "--first-parent",
        "--reverse",
        "-m",
        "--no-renames",
        "--no-abbrev",
        "--raw",
        "-z",
        "--format=@%H %ct",
        rev,
        "--",
        ".",
    )
    if not log_out:
        return {}

    target_pmcids = {pmcid for q in candidates for pmcid in q["pmcids"]}
    parts = log_out.decode("utf-8", "replace").split("\0")
    if parts and parts[-1] == "":
        parts.pop()

    commits: list[tuple[str, int, list[tuple[str, str, str, str, str]]]] = []
    cur_commit = ""
    cur_ts = 0
    cur_events: list[tuple[str, str, str, str, str]] = []
    needed_oids: list[str] = []
    seen_oids: set[str] = set()
    i = 0
    while i < len(parts):
        tok = parts[i]
        if tok.startswith("@"):
            if cur_commit:
                commits.append((cur_commit, cur_ts, cur_events))
            header = tok[1:].strip().split()
            if len(header) != 2:
                raise QuestError(f"{papers_path}: unexpected git log header {tok[:120]!r}")
            cur_commit, cur_ts = header[0], int(header[1])
            cur_events = []
            i += 1
            continue
        meta = tok[1:] if tok.startswith("\n") else tok
        match = _RAW_GIT_CHANGE_RE.fullmatch(meta)
        if not match or not cur_commit or i + 1 >= len(parts):
            raise QuestError(f"{papers_path}: unexpected git log entry {tok[:120]!r}")
        new_mode, new_oid, status = match.groups()
        repo_path = parts[i + 1]
        i += 2
        if prefix:
            if not repo_path.startswith(prefix):
                continue
            rel = repo_path[len(prefix) :]
        else:
            rel = repo_path
        rparts = rel.split("/")
        if (
            len(rparts) >= 2
            and rparts[-1] in ("paper.yaml", "experiments.yaml", "claims.yaml", "links.yaml")
            and rparts[-2] in target_pmcids
        ):
            ev_status = "L" if new_mode == "120000" else status
            folder_key = "/".join(rparts[:-1])
            kind = rparts[-1][:-5]
            cur_events.append((ev_status, folder_key, rparts[-2], kind, new_oid))
            if ev_status not in ("D", "L") and new_oid not in seen_oids:
                seen_oids.add(new_oid)
                needed_oids.append(new_oid)
        elif (
            len(rparts) >= 3
            and rparts[-2] == "reviews"
            and rparts[-1].endswith(".yaml")
            and rparts[-3] in target_pmcids
        ):
            ev_status = "D" if new_mode == "120000" else status
            folder_key = "/".join(rparts[:-2])
            cur_events.append((ev_status, folder_key, rparts[-3], f"review:{rparts[-1]}", new_oid))
            if ev_status != "D" and new_oid not in seen_oids:
                seen_oids.add(new_oid)
                needed_oids.append(new_oid)
    if cur_commit:
        commits.append((cur_commit, cur_ts, cur_events))

    if not commits or not needed_oids:
        return {}

    blobs = _git_cat_file_batch(papers_path, needed_oids)
    excl_src = LEADERBOARD_EXCLUDED_CONTRIBUTORS if excluded_contributors is None else excluded_contributors
    excl_cf = frozenset(h.casefold() for h in excl_src)
    ledger_excl_cf = frozenset(h.casefold() for h in LEADERBOARD_EXCLUDED_CONTRIBUTORS)
    repo_path_obj = Path(repo_root) if repo_root is not None else None
    yaml_cache: dict[str, dict[str, Any] | None] = {}
    entry_cache: dict[tuple[str, str, str, str | None, str], tuple[bool, str | None]] = {}
    review_cache: dict[tuple[str, str, str], str | None] = {}

    folders: dict[str, dict[str, Any]] = {}
    folders_by_pmcid: dict[str, set[str]] = {}
    folder_entered: dict[str, tuple[str | None, list[str]] | None] = {}
    entered_by_pmcid: dict[str, tuple[str | None, list[str]]] = {}
    remaining = list(candidates)
    active_target_pmcids = {p for q in remaining for p in q["pmcids"]}
    derived: dict[str, dict[str, Any]] = {}
    seen_slugs = {s.casefold() for s in existing_slugs}
    max_commit_ts = 0

    for _commit_sha, commit_ts, events in commits:
        if commit_ts > max_commit_ts:
            max_commit_ts = commit_ts
        if not remaining:
            break
        if not events:
            continue
        touched_folders: set[str] = set()
        touched_pmcids: set[str] = set()
        for status, folder_key, pmcid, kind, new_oid in events:
            if pmcid not in active_target_pmcids:
                continue
            touched_folders.add(folder_key)
            touched_pmcids.add(pmcid)
            state = folders.get(folder_key)
            if state is None:
                state = {
                    "pmcid": pmcid,
                    "paper": None,
                    "experiments": None,
                    "claims": None,
                    "links": None,
                    "reviews": {},
                }
                folders[folder_key] = state
                folders_by_pmcid.setdefault(pmcid, set()).add(folder_key)
            if kind in ("paper", "experiments", "claims", "links"):
                if status == "D":
                    state[kind] = None
                elif status == "L":
                    state[kind] = _SYMLINK_OID
                else:
                    state[kind] = new_oid
            else:
                rev_name = kind.split(":", 1)[1]
                if status == "D":
                    state["reviews"].pop(rev_name, None)
                else:
                    state["reviews"][rev_name] = new_oid
            if (
                state["paper"] is None
                and state["experiments"] is None
                and state["claims"] is None
                and state["links"] is None
                and not state["reviews"]
            ):
                folders.pop(folder_key, None)
                folder_entered.pop(folder_key, None)
                p_folders = folders_by_pmcid.get(pmcid)
                if p_folders is not None:
                    p_folders.discard(folder_key)
                    if not p_folders:
                        folders_by_pmcid.pop(pmcid, None)

        if not touched_folders:
            continue

        for folder_key in touched_folders:
            state = folders.get(folder_key)
            if state is None:
                continue
            folder_entered[folder_key] = _git_entry_from_state(
                state,
                state["pmcid"],
                blobs,
                yaml_cache=yaml_cache,
                entry_cache=entry_cache,
                review_cache=review_cache,
                repo_root=repo_path_obj,
                reg=reg,
            )

        for pmcid in touched_pmcids:
            chosen: tuple[str | None, list[str]] | None = None
            for folder_key in sorted(folders_by_pmcid.get(pmcid, ())):
                parsed = folder_entered.get(folder_key)
                if parsed is not None:
                    chosen = parsed
                    break
            if chosen is not None:
                entered_by_pmcid[pmcid] = chosen
            else:
                entered_by_pmcid.pop(pmcid, None)

        still_remaining: list[dict[str, Any]] = []
        commit_date = datetime.fromtimestamp(max_commit_ts, timezone.utc).strftime("%Y-%m-%d")
        for quest in remaining:
            slug = quest["slug"]
            if not any(p in touched_pmcids for p in quest["pmcids"]):
                still_remaining.append(quest)
                continue
            raw_goal = quest.get("goal_count")
            goal = len(quest["pmcids"]) if raw_goal is None else int(raw_goal)
            entered_count = sum(1 for p in quest["pmcids"] if p in entered_by_pmcid)
            if entered_count < goal:
                still_remaining.append(quest)
                continue
            raw_rec = {
                "completed_at": commit_date,
                "goal_count": goal,
                "pmcids": list(quest["pmcids"]),
                "completed_by": _build_git_wall_rows(quest, entered_by_pmcid, excl_cf),
            }
            _, validated_rec = _validate_completion_record(
                slug, raw_rec, seen_slugs=seen_slugs, excluded_cf=ledger_excl_cf
            )
            derived[slug] = validated_rec
        prev_remaining_len = len(remaining)
        remaining = still_remaining
        if len(remaining) != prev_remaining_len:
            active_target_pmcids = {p for q in remaining for p in q["pmcids"]}

    if q_cache_key is not None and cache_dir is not None:
        from a4b._build_cache import BuildCache

        with BuildCache(cache_dir) as bc:
            bc.put_json("git_first_commits", q_cache_key, {"head": cur_head, "derived": derived})
    return derived


def _validate_ledger_against_quests(
    ledger: dict[str, dict[str, Any]],
    quests: list[dict[str, Any]],
) -> None:
    by_slug = {q["slug"]: q for q in quests}
    orphan = sorted(set(ledger) - set(by_slug))
    if orphan:
        raise QuestError(
            f"quest completions ledger contains unknown quest slug(s) not in manifest: {orphan}"
        )
    for slug, rec in ledger.items():
        q = by_slug[slug]
        if (
            q.get("status") == "completed"
            or q.get("completed_at") is not None
            or q.get("completed_by") is not None
        ):
            raise QuestError(
                f"quest {slug!r} cannot appear in both manifest completion fields and completions ledger"
            )
        q_pmcids = [p.strip().upper() for p in q["pmcids"]]
        q_goal = len(q_pmcids) if q.get("goal_count") is None else int(q["goal_count"])
        if rec["goal_count"] != q_goal:
            raise QuestError(
                f"quest completion {slug!r} goal_count ({rec['goal_count']}) disagrees with manifest goal_count ({q_goal})"
            )
        if rec["pmcids"] != q_pmcids:
            raise QuestError(f"quest completion {slug!r} pmcids disagree with manifest targets")


def freeze_completed_quests(
    quests: list[dict[str, Any]] | None = None,
    *,
    papers_by_id: dict[str, dict[str, Any]],
    reviews_by_paper: dict[str, dict[str, Any]] | None = None,
    quests_path: str | Path | None = None,
    completions_path: str | Path | None = None,
    excluded_contributors: frozenset[str] | set[str] | None = None,
    completed_at: str | None = None,
    papers_root: str | Path | None = None,
    persist: bool = True,
    reg: Any = None,
    repo_root: str | Path | None = None,
    cache_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Record any active quest newly reaching goal_count into quest_completions.yaml without altering existing entries."""
    quest_list = load_quests(quests_path) if quests is None else list(quests)
    ledger_path = Path(QUEST_COMPLETIONS_FILE if completions_path is None else completions_path)
    _check_ledger_path(ledger_path)
    existing = load_quest_completions(ledger_path)
    _validate_ledger_against_quests(existing, quest_list)

    excl_src = LEADERBOARD_EXCLUDED_CONTRIBUTORS if excluded_contributors is None else excluded_contributors
    excl_cf = frozenset(h.casefold() for h in excl_src)
    if papers_root is not None:
        papers_path = Path(papers_root)
        if papers_path.is_symlink():
            raise QuestError(f"{papers_path}: papers directory must not be a symbolic link")
        git_derived = derive_quest_completions_from_git(
            quest_list,
            papers_path,
            excluded_contributors=excl_src,
            existing_slugs=set(existing),
            reg=reg,
            repo_root=repo_root,
            cache_dir=cache_dir,
        )
        _ensure_git_history_for_at_goal_candidates(
            quest_list,
            papers_path,
            papers_by_id=papers_by_id,
            excluded_slugs=set(existing) | set(git_derived),
        )
        if completed_at is not None:
            for slug, rec in git_derived.items():
                requested_at, requested_date = _parse_completed_at(completed_at, slug)
                git_date = _completed_at_utc_date(rec["completed_at"], slug)
                if requested_date < git_date:
                    raise QuestError(
                        f"quest {slug!r} cannot be backdated to {requested_at!r} "
                        f"(earliest goal commit in git history is {rec['completed_at']!r})"
                    )
                rec["completed_at"] = requested_at
    else:
        git_derived = {}
    if not persist:
        updated = {**existing, **git_derived}
        return {
            "ledger_path": str(ledger_path),
            "frozen_now": sorted(git_derived),
            "already_frozen": sorted(existing),
            "total_frozen": len(updated),
            "changed": False,
            "ledger": updated,
        }

    evaluated = _evaluate_quests(
        quest_list,
        papers_by_id=papers_by_id,
        reviews_by_paper=reviews_by_paper,
        excluded_contributors=excl_src,
    )

    newly_frozen: dict[str, dict[str, Any]] = {}
    already_frozen: list[str] = []
    seen_slugs = {s.casefold() for s in existing}
    for ev in evaluated:
        quest = ev["quest"]
        slug = quest["slug"]
        if slug in existing:
            already_frozen.append(slug)
            continue
        if slug in git_derived:
            _, validated_rec = _validate_completion_record(
                slug, git_derived[slug], seen_slugs=seen_slugs, excluded_cf=excl_cf
            )
            newly_frozen[slug] = validated_rec
            continue
        if ev["manifest_status"] != "active" or ev["progress_status"] != "completed":
            continue
        freeze_date = (
            _validate_completed_at(completed_at, slug)
            if completed_at is not None
            else datetime.now(timezone.utc).strftime("%Y-%m-%d")
        )
        raw_rec = {
            "completed_at": freeze_date,
            "goal_count": ev["total"],
            "pmcids": list(quest["pmcids"]),
            "completed_by": [dict(row) for row in ev["wall_rows"]],
        }
        _, validated_rec = _validate_completion_record(
            slug, raw_rec, seen_slugs=seen_slugs, excluded_cf=excl_cf
        )
        newly_frozen[slug] = validated_rec

    updated = {**existing, **newly_frozen}
    if newly_frozen:
        _write_ledger_atomic(ledger_path, updated)

    return {
        "ledger_path": str(ledger_path),
        "frozen_now": sorted(newly_frozen),
        "already_frozen": sorted(already_frozen),
        "total_frozen": len(updated),
        "changed": bool(newly_frozen),
    }


def summarize_quests(
    quests: list[dict[str, Any]],
    *,
    papers_by_id: dict[str, dict[str, Any]],
    reviews_by_paper: dict[str, dict[str, Any]] | None = None,
    excluded_contributors: frozenset[str] | set[str] | None = None,
    frozen_completions: dict[str, dict[str, Any]] | None = None,
    completions_path: str | Path | None = None,
    papers_root: str | Path | None = None,
    reg: Any = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Compute progress counts, target statuses, and immutable frozen Completed-by walls without mutating inputs."""
    rows: list[dict[str, Any]] = []
    counts = {"total": 0, "active": 0, "completed": 0, "archived": 0}
    excl_src = LEADERBOARD_EXCLUDED_CONTRIBUTORS if excluded_contributors is None else excluded_contributors
    excl_cf = frozenset(h.casefold() for h in excl_src)
    ledger = (
        _validate_completions_map(frozen_completions, excluded_cf=frozenset())
        if frozen_completions is not None
        else load_quest_completions(completions_path)
    )
    if papers_root is not None and Path(papers_root).is_symlink():
        raise QuestError(f"{papers_root}: papers directory must not be a symbolic link")
    if frozen_completions is None and papers_root is not None:
        git_derived = derive_quest_completions_from_git(
            quests,
            papers_root,
            excluded_contributors=excl_src,
            existing_slugs=set(ledger),
            reg=reg,
            repo_root=repo_root,
        )
        _ensure_git_history_for_at_goal_candidates(
            quests,
            papers_root,
            papers_by_id=papers_by_id,
            excluded_slugs=set(ledger) | set(git_derived),
        )
        if git_derived:
            ledger = {**ledger, **git_derived}
    _validate_ledger_against_quests(ledger, quests)
    evaluated = _evaluate_quests(
        quests,
        papers_by_id=papers_by_id,
        reviews_by_paper=reviews_by_paper,
        excluded_contributors=excl_src,
    )

    for ev in evaluated:
        quest = ev["quest"]
        slug = quest["slug"]
        manifest_status = ev["manifest_status"]
        progress_status = ev["progress_status"]
        total = ev["total"]
        ledger_entry = ledger.get(slug)

        if progress_status == "archived":
            out_status = "archived"
            completed = ev["completed"]
            if ledger_entry is not None:
                completed_at: str | None = ledger_entry["completed_at"]
                completed_by = [
                    dict(row) for row in ledger_entry["completed_by"] if row["contributor"].casefold() not in excl_cf
                ]
            elif ev["manifest_frozen_by"] is not None:
                completed_at = ev["manifest_frozen_at"]
                completed_by = [
                    dict(row) for row in ev["manifest_frozen_by"] if row["contributor"].casefold() not in excl_cf
                ]
            else:
                completed_at = None
                completed_by = [dict(row) for row in ev["wall_rows"]]
        elif ledger_entry is not None:
            out_status = "completed"
            completed = total
            completed_at = ledger_entry["completed_at"]
            completed_by = [
                dict(row) for row in ledger_entry["completed_by"] if row["contributor"].casefold() not in excl_cf
            ]
        elif manifest_status == "completed":
            assert ev["manifest_frozen_at"] is not None and ev["manifest_frozen_by"] is not None
            out_status = progress_status
            completed = total if out_status == "completed" else ev["completed"]
            completed_at = ev["manifest_frozen_at"] if out_status == "completed" else None
            completed_by = [
                dict(row) for row in ev["manifest_frozen_by"] if row["contributor"].casefold() not in excl_cf
            ]
        else:
            out_status = "active"
            completed = ev["completed"]
            completed_at = None
            completed_by = [dict(row) for row in ev["wall_rows"]]

        pct = round(100.0 * completed / total, 1) if total > 0 else 0.0
        counts["total"] += 1
        counts[out_status] += 1

        rows.append(
            {
                "slug": slug,
                "title": quest["title"],
                "summary": quest["summary"],
                "proposer": quest["proposer"],
                "manifest_status": manifest_status,
                "status": out_status,
                "completed": completed,
                "total": total,
                "entered_count": ev["entered_count"],
                "pct": pct,
                "completed_at": completed_at,
                "pmcids": list(quest["pmcids"]),
                "targets": ev["targets"],
                "completed_by": completed_by,
            }
        )

    return {
        "schema_version": _SCHEMA_VERSION,
        "counts": counts,
        "quests": rows,
    }


def _manifest_frozen_snapshot(
    quest: dict[str, Any], *, excluded_cf: frozenset[str] = frozenset()
) -> dict[str, Any] | None:
    if quest.get("status") != "completed" and quest.get("completed_at") is None and quest.get("completed_by") is None:
        return None
    if quest.get("completed_at") is None or quest.get("completed_by") is None:
        raise QuestError(f"quest {quest['slug']!r} has incomplete frozen completion fields")
    pmcids = [p.strip().upper() for p in quest["pmcids"]]
    goal_count = len(pmcids) if quest.get("goal_count") is None else int(quest["goal_count"])
    return {
        "completed_at": _validate_completed_at(quest["completed_at"], quest["slug"]),
        "goal_count": goal_count,
        "pmcids": pmcids,
        "completed_by": _validate_completed_by(
            quest["completed_by"], quest["slug"], max_papers=len(pmcids), excluded_cf=excluded_cf
        ),
    }


def _check_frozen_record_against_git(
    slug: str,
    rec: dict[str, Any],
    quest: dict[str, Any],
    papers_root: Path,
    *,
    excluded_contributors: frozenset[str] | set[str] | None,
    reg: Any,
    repo_root: str | Path | None,
) -> None:
    if problem := _git_history_problem(papers_root):
        raise QuestError(problem)
    probe_quest = {
        "slug": slug,
        "status": "active",
        "pmcids": [p.strip().upper() for p in quest["pmcids"]],
        "goal_count": len(quest["pmcids"]) if quest.get("goal_count") is None else int(quest["goal_count"]),
    }
    derived = derive_quest_completions_from_git(
        [probe_quest],
        papers_root,
        excluded_contributors=excluded_contributors,
        reg=reg,
        repo_root=repo_root,
    )
    if slug not in derived:
        raise QuestError(
            f"quest completion {slug!r} cannot be frozen because git history has not reached goal_count"
        )
    git_rec = derived[slug]
    rec_date = _completed_at_utc_date(rec["completed_at"], slug)
    git_date = _completed_at_utc_date(git_rec["completed_at"], slug)
    if rec_date < git_date:
        raise QuestError(
            f"quest completion {slug!r} completed_at {rec['completed_at']!r} is backdated before "
            f"git goal commit date {git_rec['completed_at']!r}"
        )
    if rec["completed_by"] != git_rec["completed_by"]:
        raise QuestError(
            f"quest completion {slug!r} completed_by disagrees with git goal commit wall on {git_date.isoformat()}"
        )


def verify_quest_immutability(
    base_quests: list[dict[str, Any]],
    head_quests: list[dict[str, Any]],
    base_completions: dict[str, dict[str, Any]],
    head_completions: dict[str, dict[str, Any]],
    *,
    base_papers_root: str | Path | None = None,
    head_papers_root: str | Path | None = None,
    base_rev: str = "HEAD",
    excluded_contributors: frozenset[str] | set[str] | None = None,
    reg: Any = None,
    repo_root: str | Path | None = None,
) -> None:
    """Verify append-only ledger invariants, frozen manifest immutability, and no backdated completions."""
    excl_src = LEADERBOARD_EXCLUDED_CONTRIBUTORS if excluded_contributors is None else excluded_contributors
    excl_cf = frozenset(h.casefold() for h in excl_src)

    base_ledger = _validate_completions_map(base_completions, excluded_cf=excl_cf)
    head_ledger = _validate_completions_map(head_completions, excluded_cf=excl_cf)
    _validate_ledger_against_quests(base_ledger, base_quests)
    _validate_ledger_against_quests(head_ledger, head_quests)

    base_by_slug = {q["slug"]: q for q in base_quests}
    head_by_slug = {q["slug"]: q for q in head_quests}

    for slug, base_rec in base_ledger.items():
        if slug not in head_ledger:
            raise QuestError(f"quest completions ledger is append-only: cannot remove {slug!r}")
        head_rec = head_ledger[slug]
        if head_rec != base_rec:
            raise QuestError(f"quest completions ledger is immutable: cannot alter existing entry {slug!r}")

    for slug, base_q in base_by_slug.items():
        base_frozen = _manifest_frozen_snapshot(base_q, excluded_cf=excl_cf)
        if base_frozen is None:
            continue
        if slug not in head_by_slug:
            raise QuestError(f"completed quest {slug!r} cannot be removed from manifest")
        head_q = head_by_slug[slug]
        if head_q.get("status") not in ("completed", "archived"):
            raise QuestError(f"completed quest {slug!r} cannot be reopened to status {head_q.get('status')!r}")
        head_frozen = _manifest_frozen_snapshot(head_q, excluded_cf=excl_cf)
        if head_frozen != base_frozen:
            raise QuestError(f"completed quest {slug!r} manifest completion record is immutable")

    if base_papers_root is not None:
        base_papers_path = Path(base_papers_root)
        if problem := _git_history_problem(base_papers_path):
            raise QuestError(problem)
        base_git_derived = derive_quest_completions_from_git(
            base_quests,
            base_papers_path,
            excluded_contributors=excl_src,
            existing_slugs=set(base_ledger),
            reg=reg,
            repo_root=repo_root,
            rev=base_rev,
        )
        for slug in base_git_derived:
            base_q = base_by_slug[slug]
            if slug not in head_by_slug:
                raise QuestError(f"quest {slug!r} reached goal in base history and cannot be removed from manifest")
            head_q = head_by_slug[slug]
            b_pmcids = [p.strip().upper() for p in base_q["pmcids"]]
            h_pmcids = [p.strip().upper() for p in head_q["pmcids"]]
            b_goal = len(b_pmcids) if base_q.get("goal_count") is None else int(base_q["goal_count"])
            h_goal = len(h_pmcids) if head_q.get("goal_count") is None else int(head_q["goal_count"])
            if h_pmcids != b_pmcids or h_goal != b_goal:
                raise QuestError(
                    f"quest {slug!r} reached goal in base history; cannot modify targets or goal_count"
                )
            if (
                head_q.get("status") != "active"
                and slug not in head_ledger
                and _manifest_frozen_snapshot(head_q, excluded_cf=excl_cf) is None
            ):
                raise QuestError(
                    f"quest {slug!r} reached goal in base history; freeze completion before archiving"
                )

    check_papers = head_papers_root if head_papers_root is not None else base_papers_root
    if check_papers is not None:
        papers_path = Path(check_papers)
        if base_papers_root is None or papers_path != Path(base_papers_root):
            if problem := _git_history_problem(papers_path):
                raise QuestError(problem)
        for slug in sorted(set(head_ledger) - set(base_ledger)):
            _check_frozen_record_against_git(
                slug,
                head_ledger[slug],
                head_by_slug[slug],
                papers_path,
                excluded_contributors=excl_src,
                reg=reg,
                repo_root=repo_root,
            )
        for slug, head_q in head_by_slug.items():
            head_frozen = _manifest_frozen_snapshot(head_q, excluded_cf=excl_cf)
            if head_frozen is None:
                continue
            base_q = base_by_slug.get(slug)
            if base_q is not None and _manifest_frozen_snapshot(base_q, excluded_cf=excl_cf) is not None:
                continue
            _check_frozen_record_against_git(
                slug,
                head_frozen,
                head_q,
                papers_path,
                excluded_contributors=excl_src,
                reg=reg,
                repo_root=repo_root,
            )


def _resolve_git_commit(repo_root: Path, ref: str) -> str:
    if not isinstance(ref, str) or not ref or ref.startswith("-"):
        raise QuestError(f"invalid git reference {ref!r}")
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "rev-parse",
                "--verify",
                "--quiet",
                "--end-of-options",
                f"{ref}^{{commit}}",
            ],
            capture_output=True,
            text=True,
            timeout=_GIT_HISTORY_TIMEOUT_S,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise QuestError(f"{repo_root}: git rev-parse failed for {ref!r} ({type(exc).__name__}: {exc})") from exc
    commit_oid = proc.stdout.strip()
    if proc.returncode != 0 or not commit_oid or set(commit_oid) == {"0"}:
        raise QuestError(f"{repo_root}: git revision {ref!r} does not resolve to a commit")
    return commit_oid


def _git_blob_text_at_ref(repo_root: Path, ref: str, rel_path: str) -> str | None:
    commit_oid = _resolve_git_commit(repo_root, ref)
    try:
        exists = subprocess.run(
            ["git", "-C", str(repo_root), "cat-file", "-e", f"{commit_oid}:{rel_path}"],
            capture_output=True,
            timeout=_GIT_HISTORY_TIMEOUT_S,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise QuestError(f"{repo_root}: git cat-file failed ({type(exc).__name__}: {exc})") from exc
    if exists.returncode != 0:
        return None
    raw = _git_stdout(repo_root, "show", f"{commit_oid}:{rel_path}")
    if raw is None:
        raise QuestError(f"{repo_root}: failed to read {ref}:{rel_path}")
    if len(raw) > _MAX_LEDGER_BYTES:
        raise QuestError(f"{ref}:{rel_path} exceeds {_MAX_LEDGER_BYTES} bytes")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise QuestError(f"{ref}:{rel_path} is not valid UTF-8 text: {exc}") from exc


def verify_quest_immutability_against_git_ref(
    repo_root: str | Path,
    base_ref: str = "HEAD~1",
    *,
    quests_rel: str = "src/a4b/quests.yaml",
    completions_rel: str = "src/a4b/quest_completions.yaml",
    papers_rel: str = "papers",
    reg: Any = None,
) -> None:
    """Verify working-tree quests.yaml and quest_completions.yaml against ``base_ref`` in ``repo_root``."""
    root = Path(repo_root)
    base_commit = _resolve_git_commit(root, base_ref)
    head_quests = load_quests(root / quests_rel)
    head_completions = load_quest_completions(root / completions_rel)

    base_quests_raw = _git_blob_text_at_ref(root, base_commit, quests_rel)
    base_completions_raw = _git_blob_text_at_ref(root, base_commit, completions_rel)
    base_quests = _parse_quests_text(base_quests_raw, f"{base_ref}:{quests_rel}") if base_quests_raw is not None else []
    base_completions = (
        _parse_quest_completions_text(base_completions_raw, f"{base_ref}:{completions_rel}")
        if base_completions_raw is not None
        else {}
    )
    papers_path = root / papers_rel
    if problem := _git_history_problem(papers_path, expected_root=root):
        raise QuestError(problem)
    verify_quest_immutability(
        base_quests,
        head_quests,
        base_completions,
        head_completions,
        base_papers_root=papers_path,
        head_papers_root=papers_path,
        base_rev=base_commit,
        reg=reg,
        repo_root=root,
    )
