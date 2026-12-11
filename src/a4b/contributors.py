"""Contributor-name helpers that need no optional dependencies (shared by site export and the review commands)."""

from __future__ import annotations

from typing import Any

NO_CONTRIBUTOR_LABEL = "No contributor recorded"
LEADERBOARD_EXCLUDED_CONTRIBUTORS: frozenset[str] = frozenset({"harlan144"})


def _normalise_contributor_name(raw: Any, where: str, field: str = "provenance.contributor") -> str | None:
    if raw is not None and not isinstance(raw, str):
        raise ValueError(f"{where}: {field} must be a string, got {type(raw).__name__}")
    key = raw.strip() if isinstance(raw, str) and raw.strip() else None
    if key is not None:
        if not key.isprintable():
            raise ValueError(f"{where}: {field} {key!r} contains non-printable characters")
        if key.casefold() == NO_CONTRIBUTOR_LABEL.casefold():
            raise ValueError(
                f"{where}: {field} {key!r} matches reserved label {NO_CONTRIBUTOR_LABEL!r}"
            )
    return key


def _entry_contributor_key(entry: dict[str, Any]) -> str | None:
    where = entry.get("dir") or entry.get("paper_id") or entry["paper"].get("paper_id") or "<entry>"
    prov = entry["paper"].get("provenance")
    raw = prov.get("contributor") if isinstance(prov, dict) else None
    return _normalise_contributor_name(raw, where)
