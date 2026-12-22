"""System-set claim verification status derivation and trusted storage (KAN-103)."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from a4b._common import read_regular_file
from a4b.claims_hash import ClaimsHashError, claims_content_sha256
from a4b.registry import find_repo_root
from a4b.schema_v02 import qualified_id

VERIFICATION_STATUSES = ("unverified", "machine_verified", "reader_verified", "disputed")
DEFAULT_VERIFICATION_STATUS = "unverified"
VERIFICATION_SCHEMA_VERSION = "claim-verification-0.1"
TRUSTED_VERIFICATIONS_DIRNAME = "trusted_verifications"
MAX_VERIFICATION_JSON_BYTES = 1_000_000
COMPLETENESS_STATUSES = ("checked", "not_checked", "error")
COMPLETENESS_KEYS = frozenset({
    "status",
    "n_figures",
    "n_tables",
    "n_uncovered_figures",
    "n_uncovered_tables",
    "all_main_figures_tables_covered",
})

VERIFICATION_LABELS: dict[str, str] = {
    "unverified": "not yet verified",
    "machine_verified": "machine verified (quote matched)",
    "reader_verified": "reader verified",
    "disputed": "disputed",
}

_SAFE_PAPER_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_OPEN_ACCESS = "open_access_reuse"
_NO_REUSE_ACCESS = "free_to_read_no_reuse"
_FETCHED_TEXT_SOURCES = frozenset({"fetched", "cache"})


def verification_label(status: str) -> str:
    """Return the plain-language label for a system verification status."""
    if status not in VERIFICATION_LABELS:
        raise ValueError(f"unknown claim verification status {status!r}")
    return VERIFICATION_LABELS[status]


def _claims_content_digest(claims_raw: bytes) -> str | None:
    try:
        return claims_content_sha256(claims_raw)
    except ClaimsHashError:
        return None


def machine_statuses_from_check(entry: dict[str, Any], out: dict[str, Any]) -> dict[str, str]:
    """Derive per-claim machine grounding statuses from a `paper_check_v02.check_entry` run.

    Only an `open_access_reuse` entry (with a non-empty `locator.quote`) or a `free_to_read_no_reuse`
    entry (with non-empty `locator.sentence_sha256` and `locator.short_anchor`) that passed check
    against fetched/cached text earns `machine_verified`.
    """
    paper = entry.get("paper") if isinstance(entry, dict) else None
    claims_doc = entry.get("claims") if isinstance(entry, dict) else None
    if not isinstance(paper, dict) or not isinstance(claims_doc, dict):
        return {}
    paper_id = str(paper.get("paper_id") or "")
    claims = claims_doc.get("claims")
    if not paper_id or not isinstance(claims, list):
        return {}

    access_status = paper.get("access_status")
    oa_fetched_passed = (
        out.get("result") == "passed"
        and access_status in (_OPEN_ACCESS, _NO_REUSE_ACCESS)
        and out.get("text_source") in _FETCHED_TEXT_SOURCES
    )
    statuses: dict[str, str] = {}
    for claim in claims:
        if not isinstance(claim, dict):
            continue
        raw_cid = claim.get("claim_id")
        if not isinstance(raw_cid, str) or not raw_cid:
            continue
        qid = qualified_id(paper_id, raw_cid)
        loc = claim.get("locator")
        if isinstance(loc, dict) and access_status == _OPEN_ACCESS:
            quote = loc.get("quote")
            has_quote = isinstance(quote, str) and bool(quote.strip())
        elif isinstance(loc, dict) and access_status == _NO_REUSE_ACCESS:
            sha = loc.get("sentence_sha256")
            anchor = loc.get("short_anchor")
            has_quote = (
                isinstance(sha, str)
                and bool(sha.strip())
                and isinstance(anchor, str)
                and bool(anchor.strip())
            )
        else:
            has_quote = False
        statuses[qid] = "machine_verified" if (oa_fetched_passed and has_quote) else DEFAULT_VERIFICATION_STATUS
    return statuses


def _require_non_bool_int(val: Any, label: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ValueError(f"{label} must be a non-negative integer, got {val!r}")
    return val


def validate_completeness_record(comp: Any, *, source: str = "completeness") -> dict[str, Any]:
    """Validate a persisted non-quoting `completeness` summary block loudly."""
    if not isinstance(comp, dict):
        raise ValueError(f"{source}: completeness must be a JSON object")
    actual_keys = set(comp.keys())
    if actual_keys != COMPLETENESS_KEYS:
        missing = sorted(COMPLETENESS_KEYS - actual_keys)
        extra = sorted(actual_keys - COMPLETENESS_KEYS)
        parts = []
        if missing:
            parts.append(f"missing {missing}")
        if extra:
            parts.append(f"extra {extra}")
        raise ValueError(f"{source}: completeness has unexpected keys ({', '.join(parts)})")
    status = comp["status"]
    if not isinstance(status, str) or status not in COMPLETENESS_STATUSES:
        raise ValueError(f"{source}: invalid completeness status {status!r}")
    n_figures = _require_non_bool_int(comp["n_figures"], f"{source}: completeness.n_figures")
    n_tables = _require_non_bool_int(comp["n_tables"], f"{source}: completeness.n_tables")
    n_uncovered_figures = _require_non_bool_int(
        comp["n_uncovered_figures"], f"{source}: completeness.n_uncovered_figures"
    )
    n_uncovered_tables = _require_non_bool_int(
        comp["n_uncovered_tables"], f"{source}: completeness.n_uncovered_tables"
    )
    if n_uncovered_figures > n_figures:
        raise ValueError(
            f"{source}: completeness.n_uncovered_figures ({n_uncovered_figures}) exceeds n_figures ({n_figures})"
        )
    if n_uncovered_tables > n_tables:
        raise ValueError(
            f"{source}: completeness.n_uncovered_tables ({n_uncovered_tables}) exceeds n_tables ({n_tables})"
        )
    all_cov = comp["all_main_figures_tables_covered"]
    if not isinstance(all_cov, bool):
        raise ValueError(
            f"{source}: completeness.all_main_figures_tables_covered must be a boolean, got {all_cov!r}"
        )
    expected_cov = (
        status == "checked"
        and (n_figures + n_tables) >= 1
        and n_uncovered_figures == 0
        and n_uncovered_tables == 0
    )
    if all_cov is not expected_cov:
        raise ValueError(
            f"{source}: completeness.all_main_figures_tables_covered ({all_cov}) disagrees with "
            f"status={status!r}, n_figures={n_figures}, n_tables={n_tables}, "
            f"n_uncovered_figures={n_uncovered_figures}, n_uncovered_tables={n_uncovered_tables}"
        )
    return {
        "status": status,
        "n_figures": n_figures,
        "n_tables": n_tables,
        "n_uncovered_figures": n_uncovered_figures,
        "n_uncovered_tables": n_uncovered_tables,
        "all_main_figures_tables_covered": all_cov,
    }


def completeness_summary_from_check(raw: Any, *, source: str = "completeness") -> dict[str, Any]:
    """Extract a strictly non-quoting 6-field completeness summary from check_completeness output or None."""
    if raw is None:
        return {
            "status": "not_checked",
            "n_figures": 0,
            "n_tables": 0,
            "n_uncovered_figures": 0,
            "n_uncovered_tables": 0,
            "all_main_figures_tables_covered": False,
        }
    if not isinstance(raw, Mapping):
        raise ValueError(f"{source}: completeness must be a mapping or None")
    status = raw.get("status")
    if not isinstance(status, str) or status not in COMPLETENESS_STATUSES:
        raise ValueError(f"{source}: invalid completeness status {status!r}")

    if status == "checked":
        if "n_figures" not in raw or "n_tables" not in raw:
            raise ValueError(f"{source}: checked completeness must include n_figures and n_tables")
        n_figures = _require_non_bool_int(raw["n_figures"], f"{source}: n_figures")
        n_tables = _require_non_bool_int(raw["n_tables"], f"{source}: n_tables")
        if "n_uncovered_figures" in raw:
            n_uncovered_figures = _require_non_bool_int(raw["n_uncovered_figures"], f"{source}: n_uncovered_figures")
        elif "uncovered_figures" in raw and isinstance(raw["uncovered_figures"], (list, tuple, set, frozenset)):
            n_uncovered_figures = len(raw["uncovered_figures"])
        else:
            raise ValueError(f"{source}: checked completeness must include n_uncovered_figures or uncovered_figures")
        if "n_uncovered_tables" in raw:
            n_uncovered_tables = _require_non_bool_int(raw["n_uncovered_tables"], f"{source}: n_uncovered_tables")
        elif "uncovered_tables" in raw and isinstance(raw["uncovered_tables"], (list, tuple, set, frozenset)):
            n_uncovered_tables = len(raw["uncovered_tables"])
        else:
            raise ValueError(f"{source}: checked completeness must include n_uncovered_tables or uncovered_tables")
    else:
        n_figures = _require_non_bool_int(raw.get("n_figures", 0), f"{source}: n_figures")
        n_tables = _require_non_bool_int(raw.get("n_tables", 0), f"{source}: n_tables")
        if "n_uncovered_figures" in raw:
            n_uncovered_figures = _require_non_bool_int(raw["n_uncovered_figures"], f"{source}: n_uncovered_figures")
        elif "uncovered_figures" in raw and isinstance(raw["uncovered_figures"], (list, tuple, set, frozenset)):
            n_uncovered_figures = len(raw["uncovered_figures"])
        else:
            n_uncovered_figures = 0
        if "n_uncovered_tables" in raw:
            n_uncovered_tables = _require_non_bool_int(raw["n_uncovered_tables"], f"{source}: n_uncovered_tables")
        elif "uncovered_tables" in raw and isinstance(raw["uncovered_tables"], (list, tuple, set, frozenset)):
            n_uncovered_tables = len(raw["uncovered_tables"])
        else:
            n_uncovered_tables = 0

    expected_cov = (
        status == "checked"
        and (n_figures + n_tables) >= 1
        and n_uncovered_figures == 0
        and n_uncovered_tables == 0
    )
    if "all_main_figures_tables_covered" in raw:
        provided_cov = raw["all_main_figures_tables_covered"]
        if not isinstance(provided_cov, bool):
            raise ValueError(f"{source}: all_main_figures_tables_covered must be a boolean")
        if provided_cov is not expected_cov:
            raise ValueError(
                f"{source}: all_main_figures_tables_covered ({provided_cov}) disagrees with status/uncovered counts"
            )

    summary = {
        "status": status,
        "n_figures": n_figures,
        "n_tables": n_tables,
        "n_uncovered_figures": n_uncovered_figures,
        "n_uncovered_tables": n_uncovered_tables,
        "all_main_figures_tables_covered": expected_cov,
    }
    return validate_completeness_record(summary, source=source)


def write_claim_verifications(
    entry_dir: str | Path,
    verifications_dir: str | Path,
    statuses: dict[str, str],
    *,
    text_source: str,
    paper_source: str,
    identity: str,
    completeness: Mapping[str, Any] | None = None,
    blind_pass_verifications: dict[str, dict[str, Any]] | None = None,
) -> Path:
    """Persist machine grounding statuses and non-quoting completeness outside contributor-editable `papers/`."""
    edir = Path(entry_dir)
    vdir = Path(verifications_dir)
    if vdir.is_symlink():
        raise ValueError(f"verifications_dir must not be a symbolic link: {vdir}")
    vdir.mkdir(parents=True, exist_ok=True)

    claims_raw = read_regular_file(edir / "claims.yaml", max_bytes=5_000_000)
    from a4b.schema_v02 import safe_yaml_load

    paper_raw = read_regular_file(edir / "paper.yaml", max_bytes=1_000_000)
    paper_doc = safe_yaml_load(paper_raw.decode("utf-8"))
    if not isinstance(paper_doc, dict) or not isinstance(paper_doc.get("paper_id"), str):
        raise ValueError(f"{edir / 'paper.yaml'}: missing paper_id")
    paper_id = paper_doc["paper_id"]
    if not _SAFE_PAPER_ID_RE.fullmatch(paper_id):
        raise ValueError(f"unsafe paper_id for verification artifact: {paper_id!r}")
    if edir.parent.parent.name == "papers" and paper_id != edir.name:
        raise ValueError(f"{edir / 'paper.yaml'}: paper_id {paper_id!r} does not match folder {edir.name!r}")

    content_sha = claims_content_sha256(claims_raw)
    if not isinstance(content_sha, str) or not _HEX64_RE.fullmatch(content_sha):
        raise ValueError(f"{edir / 'claims.yaml'}: missing claims_content_sha256")

    claims_doc = safe_yaml_load(claims_raw.decode("utf-8"))
    if not isinstance(claims_doc, dict) or not isinstance(claims_doc.get("claims"), list):
        raise ValueError(f"{edir / 'claims.yaml'}: claims.yaml must hold a mapping with a claims list")

    claims_payload: dict[str, dict[str, Any]] = {}
    for cid in sorted(statuses):
        st = statuses[cid]
        if st not in VERIFICATION_STATUSES:
            raise ValueError(f"invalid verification status {st!r} for {cid}")
        qid = qualified_id(paper_id, cid)
        claims_payload[qid] = {
            "status": st,
            "grounded_quote": st == "machine_verified",
        }

    comp_summary = completeness_summary_from_check(completeness, source=f"{paper_id}.claims.json")

    payload: dict[str, Any] = {
        "schema_version": VERIFICATION_SCHEMA_VERSION,
        "paper_id": paper_id,
        "claims_content_sha256": content_sha,
        "access_status": paper_doc.get("access_status"),
        "text_source": text_source,
        "paper_source": paper_source,
        "identity": identity,
        "completeness": comp_summary,
        "claims": claims_payload,
    }
    if blind_pass_verifications:
        bp_payload: dict[str, dict[str, Any]] = {}
        for fname in sorted(blind_pass_verifications):
            rec = blind_pass_verifications[fname]
            if not isinstance(fname, str) or not fname or "/" in fname or "\\" in fname:
                raise ValueError(f"invalid blind pass filename {fname!r}")
            sha = rec.get("sha256") if isinstance(rec, dict) else None
            if not isinstance(sha, str) or not _HEX64_RE.fullmatch(sha):
                raise ValueError(f"invalid blind pass sha256 for {fname!r}")
            bp_payload[fname] = {
                "sha256": sha,
                "grounding_verified": bool(rec.get("grounding_verified")),
            }
        payload["blind_passes"] = bp_payload

    dest = vdir / f"{paper_id}.claims.json"
    if dest.is_symlink():
        raise ValueError(f"refusing symbolic link verification artifact: {dest}")

    encoded = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{paper_id}.", suffix=".tmp", dir=vdir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
        os.replace(tmp_path, dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return dest


def remove_claim_verifications(paper_id: str, verifications_dir: str | Path) -> bool:
    """Remove `<verifications_dir>/<paper_id>.claims.json` if present, refusing symlinks."""
    if not isinstance(paper_id, str) or not _SAFE_PAPER_ID_RE.fullmatch(paper_id):
        raise ValueError(f"unsafe paper_id for verification artifact: {paper_id!r}")
    vdir = Path(verifications_dir)
    if vdir.is_symlink():
        raise ValueError(f"verifications_dir must not be a symbolic link: {vdir}")
    dest = vdir / f"{paper_id}.claims.json"
    if dest.is_symlink():
        raise ValueError(f"refusing symbolic link verification artifact: {dest}")
    if not dest.exists():
        return False
    dest.unlink()
    return True


def check_claim_verifications(
    doc: Any,
    *,
    paper_id: str | None = None,
    source: str = "claim-verification",
) -> tuple[dict[str, Any], set[str], dict[str, Any] | None]:
    """Validate a parsed `<paper_id>.claims.json` payload and return `(doc, machine_verified_qids, completeness)`."""
    if not isinstance(doc, dict):
        raise ValueError(f"{source}: verification artifact must be a JSON object")
    if doc.get("schema_version") != VERIFICATION_SCHEMA_VERSION:
        raise ValueError(f"{source}: unexpected schema_version {doc.get('schema_version')!r}")
    doc_pid = doc.get("paper_id")
    if not isinstance(doc_pid, str) or not _SAFE_PAPER_ID_RE.fullmatch(doc_pid):
        raise ValueError(f"{source}: missing or invalid paper_id {doc_pid!r}")
    if paper_id is not None and doc_pid != paper_id:
        raise ValueError(f"{source}: paper_id {doc_pid!r} does not match {paper_id!r}")

    expected_hash = doc.get("claims_content_sha256")
    if not isinstance(expected_hash, str) or not _HEX64_RE.fullmatch(expected_hash):
        raise ValueError(f"{source}: missing or invalid claims_content_sha256")

    completeness: dict[str, Any] | None = None
    if "completeness" in doc:
        completeness = validate_completeness_record(doc["completeness"], source=source)

    claims_map = doc.get("claims")
    if not isinstance(claims_map, dict):
        raise ValueError(f"{source}: claims must be an object")

    verified: set[str] = set()
    for cid, rec in claims_map.items():
        if not isinstance(cid, str) or not cid:
            raise ValueError(f"{source}: invalid claim key {cid!r}")
        if isinstance(rec, str):
            st = rec
        elif isinstance(rec, dict):
            st = rec.get("status")
        else:
            raise ValueError(f"{source}: invalid claim record for {cid!r}")
        if st not in VERIFICATION_STATUSES:
            raise ValueError(f"{source}: invalid status {st!r} for {cid!r}")
        if st == "machine_verified":
            verified.add(qualified_id(doc_pid, cid))
    return doc, verified, completeness


def load_claim_verifications(
    paper_id: str,
    verifications_dir: str | Path,
    *,
    claims_raw: bytes | None = None,
    access_status: str | None = None,
) -> dict[str, Any] | None:
    """Load, validate, and hash-bind `<verifications_dir>/<paper_id>.claims.json`.

    Returns `None` when the artifact is absent or `paper_id` is unsafe. Validates file structure
    and `completeness` loudly before hash-binding; fails closed (`fresh=False`, empty `machine_verified`,
    `completeness=None`) when `claims_raw` is missing/mismatched or `access_status` is ineligible/mismatched.
    """
    if not isinstance(paper_id, str) or not _SAFE_PAPER_ID_RE.fullmatch(paper_id):
        return None
    vdir = Path(verifications_dir)
    if vdir.is_symlink():
        raise ValueError(f"verifications_dir must not be a symbolic link: {vdir}")
    path = vdir / f"{paper_id}.claims.json"
    try:
        raw = read_regular_file(
            path,
            max_bytes=MAX_VERIFICATION_JSON_BYTES,
            symlink_error=lambda: ValueError(f"verification artifact must not be a symbolic link: {path}"),
            non_regular_error=lambda _st: ValueError(f"verification artifact is not a regular file: {path}"),
            size_error=lambda _sz: ValueError(f"verification artifact exceeds {MAX_VERIFICATION_JSON_BYTES} bytes: {path}"),
        )
    except FileNotFoundError:
        return None
    doc = json.loads(raw.decode("utf-8"))
    validated_doc, verified_qids, raw_completeness = check_claim_verifications(
        doc, paper_id=paper_id, source=str(path)
    )

    expected_hash = validated_doc["claims_content_sha256"]
    doc_access = validated_doc.get("access_status")
    is_fresh = False
    if claims_raw is not None:
        current_hash = _claims_content_digest(claims_raw)
        if current_hash is not None and current_hash == expected_hash:
            access_ok = not ("access_status" in validated_doc and doc_access not in (_OPEN_ACCESS, _NO_REUSE_ACCESS))
            if access_ok and access_status is not None:
                access_ok = access_status in (_OPEN_ACCESS, _NO_REUSE_ACCESS) and doc_access == access_status
            is_fresh = access_ok

    return {
        "paper_id": paper_id,
        "claims_content_sha256": expected_hash,
        "access_status": doc_access,
        "fresh": is_fresh,
        "machine_verified": verified_qids if is_fresh else set(),
        "completeness": raw_completeness if is_fresh else None,
        "raw_completeness": raw_completeness,
        "doc": validated_doc,
    }


def read_trusted_completeness(
    paper_id: str,
    verifications_dir: str | Path,
    *,
    claims_raw: bytes | None = None,
    access_status: str | None = None,
) -> dict[str, Any] | None:
    """Return validated, hash-bound completeness dict if fresh and present, else `None`."""
    loaded = load_claim_verifications(
        paper_id,
        verifications_dir,
        claims_raw=claims_raw,
        access_status=access_status,
    )
    if loaded is None:
        return None
    return loaded["completeness"]


def read_machine_verifications(
    paper_id: str,
    verifications_dir: Path,
    *,
    claims_raw: bytes | None = None,
    access_status: str | None = None,
) -> set[str]:
    """Return qualified claim IDs marked `machine_verified` in `<verifications_dir>/<paper_id>.claims.json`."""
    loaded = load_claim_verifications(
        paper_id,
        verifications_dir,
        claims_raw=claims_raw,
        access_status=access_status,
    )
    if loaded is None:
        return set()
    return loaded["machine_verified"]


def read_blind_pass_verifications(
    paper_id: str,
    verifications_dir: Path,
    *,
    bp_hashes: dict[str, str] | None = None,
    claims_raw: bytes | None = None,
    access_status: str | None = None,
) -> set[str]:
    """Return blind pass filenames whose text grounding is verified in `<verifications_dir>/<paper_id>.claims.json`."""
    loaded = load_claim_verifications(
        paper_id,
        verifications_dir,
        claims_raw=claims_raw,
        access_status=access_status,
    )
    if loaded is None or not loaded["fresh"]:
        return set()
    doc = loaded["doc"]
    path = Path(verifications_dir) / f"{paper_id}.claims.json"
    if doc.get("text_source") not in _FETCHED_TEXT_SOURCES:
        return set()
    bp_map = doc.get("blind_passes")
    if bp_map is None:
        return set()
    if not isinstance(bp_map, dict):
        raise ValueError(f"{path}: blind_passes must be an object")

    verified: set[str] = set()
    for fname, rec in bp_map.items():
        if not isinstance(fname, str) or not fname or not isinstance(rec, dict):
            continue
        sha = rec.get("sha256")
        if rec.get("grounding_verified") is not True or not isinstance(sha, str) or not _HEX64_RE.fullmatch(sha):
            continue
        if bp_hashes is not None and bp_hashes.get(fname) != sha:
            continue
        verified.add(fname)
    return verified


def _is_disputed_verdict(v: dict[str, Any]) -> bool:
    return (
        v.get("verdict") == "conflicts"
        or v.get("overclaim") is True
        or v.get("data_supports") == "no"
    )


def derive_claim_verification_status(
    *,
    machine_verified: bool,
    verdicts: list[dict[str, Any]],
) -> str:
    """Derive a claim's system verification status from grounding and validated review verdicts.

    Precedence:
    1. `disputed`: any validated review (current, or stale unless the claim changed and a review
       filed after the dispute that caught its planted check supports the current version without
       dispute) records `conflicts`, `overclaim: true`, or `data_supports: 'no'`.
    2. `reader_verified`: absent dispute, at least one plant-catching validated review whose reviewed
       claim and referenced experiment(s), context(s), and model(s) match the current entry
       supports the claim (`agrees` or `different_form`).
    3. `machine_verified`: absent reader corroboration or dispute, system quote/hash grounding
       passed for the current claims content.
    4. `unverified`: default.
    """
    for v in verdicts:
        if _is_disputed_verdict(v):
            return "disputed"
    for v in verdicts:
        if v.get("verdict") in ("agrees", "different_form"):
            return "reader_verified"
    if machine_verified:
        return "machine_verified"
    return DEFAULT_VERIFICATION_STATUS


def collect_current_claim_verdicts(
    accepted: list[Any],
    out: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Collect validated review verdicts from `_accepted_reviews` items.

    - Current reviews (or stale reviews on per-claim-unchanged claims whose referenced experiments,
      contexts, and models also match the reviewed commit) that caught their planted check
      contribute supporting (`agrees`, `different_form`) and disputing verdicts on real claims.
    - Reviews that missed their planted check contribute only disputing verdicts (never
      `reader_verified`, and never clearing a stale dispute).
    - Stale reviews on edited claims (or claims whose referenced experiment/context/model changed)
      never contribute `agrees` or `different_form`. Their disputing verdicts are kept unless a
      plant-catching review filed after the dispute explicitly supports the current claim without
      disputing it (support without a filing rank never clears a ranked dispute; when a dispute has
      no filing rank, only current support clears it).
    """
    by_paper = out if out is not None else {}
    current_supported: set[tuple[str, str]] = set()
    best_support_rank: dict[tuple[str, str], int] = {}
    edited_stale_disputes: list[tuple[str, str, dict[str, Any], int | None]] = []

    for review in accepted:
        paper_id = str(review.doc.get("paper_id") or review.paper_dir.name)
        paper_claims = by_paper.setdefault(paper_id, {})
        caught_plant = getattr(review, "caught_plant", False)
        unchanged = getattr(review, "unchanged_with_deps_ids", None)
        if unchanged is None:
            unchanged = getattr(review, "unchanged_ids", frozenset())
        fully_current = bool(review.current and getattr(review, "experiments_current", True))
        rank: int | None = getattr(review, "filing_rank", None)
        edited_dispute_rank: int | None = getattr(review, "dispute_rank", None)
        if edited_dispute_rank is None:
            edited_dispute_rank = rank
        for v in review.doc["verdicts"]:
            cid = v["claim_id"]
            if cid not in review.real_ids:
                continue
            qid = qualified_id(paper_id, cid)
            disputed = _is_disputed_verdict(v)
            if fully_current or cid in unchanged:
                if disputed:
                    paper_claims.setdefault(qid, []).append(v)
                elif caught_plant and v.get("verdict") in ("agrees", "different_form"):
                    paper_claims.setdefault(qid, []).append(v)
                    key = (paper_id, qid)
                    if fully_current:
                        current_supported.add(key)
                    if rank is not None and (key not in best_support_rank or rank > best_support_rank[key]):
                        best_support_rank[key] = rank
            else:
                if not disputed:
                    continue
                edited_stale_disputes.append((paper_id, qid, v, edited_dispute_rank))

    for paper_id, qid, v, dispute_rank in edited_stale_disputes:
        key = (paper_id, qid)
        if dispute_rank is not None and key in best_support_rank:
            cleared = best_support_rank[key] > dispute_rank
        else:
            cleared = key in current_supported and dispute_rank is None
        if not cleared:
            by_paper.setdefault(paper_id, {}).setdefault(qid, []).append(v)

    return by_paper


def paper_claim_verdicts(
    papers_root: Path,
    *,
    only_dirs: set[Path] | None = None,
    invalid_reviews: list[dict[str, str]] | None = None,
    history_cache: dict[Path, Any] | None = None,
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Return validated review verdicts keyed by `paper_id` then qualified `claim_id`."""
    from a4b.reviews import _accepted_reviews

    stale: list[dict[str, str]] = []
    data_changed: list[dict[str, str]] = []
    invalid = invalid_reviews if invalid_reviews is not None else []
    accepted = _accepted_reviews(
        Path(papers_root),
        stale_reviews=stale,
        only_dirs=only_dirs,
        data_changed_reviews=data_changed,
        invalid_reviews=invalid,
        history_cache=history_cache,
        check_plant=True,
    )
    return collect_current_claim_verdicts(accepted)


def resolve_verifications_dir(
    papers_root: Path,
    *,
    verifications_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path:
    """Locate the system `trusted_verifications` directory outside contributor `papers/`."""
    if verifications_dir is not None:
        return Path(verifications_dir)
    if repo_root is not None:
        return Path(repo_root) / TRUSTED_VERIFICATIONS_DIRNAME
    local = Path(papers_root).parent / TRUSTED_VERIFICATIONS_DIRNAME
    if local.is_dir() or local.is_symlink():
        return local
    return find_repo_root() / TRUSTED_VERIFICATIONS_DIRNAME


def _entry_claim_ids(entry: dict[str, Any]) -> tuple[str, list[str], Path | None]:
    paper_id = str(entry.get("paper_id") or (entry.get("paper") or {}).get("paper_id") or "")
    qids: list[str] = []
    for item in entry.get("claims") or []:
        if isinstance(item, dict) and isinstance(item.get("claim_id"), str) and item["claim_id"]:
            qids.append(qualified_id(paper_id, item["claim_id"]))
    for item in entry.get("method_performance_claims") or []:
        if isinstance(item, dict) and isinstance(item.get("claim_id"), str) and item["claim_id"]:
            qids.append(qualified_id(paper_id, item["claim_id"]))
    pdir_val = entry.get("dir")
    pdir = Path(pdir_val) if pdir_val else None
    return paper_id, qids, pdir


def _entry_access_status(
    pdir: Path | None,
    entry: dict[str, Any] | None = None,
    *,
    paper_id: str = "",
    access_statuses: dict[str, str] | None = None,
) -> str:
    if access_statuses is not None and paper_id in access_statuses:
        acc = access_statuses[paper_id]
        return acc if isinstance(acc, str) else ""
    if isinstance(entry, dict):
        if "access_status" in entry:
            acc = entry.get("access_status")
            return acc if isinstance(acc, str) else ""
        paper = entry.get("paper")
        if isinstance(paper, dict):
            acc = paper.get("access_status")
            return acc if isinstance(acc, str) else ""
    if pdir is not None:
        ppath = pdir / "paper.yaml"
        try:
            paper_raw = read_regular_file(
                ppath,
                max_bytes=1_000_000,
                symlink_error=lambda: ValueError(f"paper.yaml must not be a symbolic link: {ppath}"),
            )
        except FileNotFoundError:
            return ""
        from a4b.schema_v02 import safe_yaml_load

        pdoc = safe_yaml_load(paper_raw.decode("utf-8"))
        if isinstance(pdoc, dict) and isinstance(pdoc.get("access_status"), str):
            return pdoc["access_status"]
        return ""
    return ""


def _merge_verdicts_by_paper(
    base: dict[str, dict[str, list[dict[str, Any]]]],
    extra: dict[str, dict[str, list[dict[str, Any]]]],
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    if not extra:
        return base
    merged: dict[str, dict[str, list[dict[str, Any]]]] = {
        pid: {qid: list(vs) for qid, vs in cmap.items()} for pid, cmap in base.items()
    }
    for pid, cmap in extra.items():
        target = merged.setdefault(pid, {})
        for qid, vs in cmap.items():
            target.setdefault(qid, []).extend(vs)
    return merged


def unverified_claim_ids(statuses: dict[str, str]) -> list[str]:
    """Return claim IDs whose verification status is explicitly `unverified`."""
    return [qid for qid, status in statuses.items() if status == DEFAULT_VERIFICATION_STATUS]


def _verif_cache_env_digest(repo_root: Path | None) -> str:
    import hashlib

    h = hashlib.sha256()
    h.update(b"a4b-verif-cache-v1\0")
    root = Path(repo_root) if repo_root is not None else find_repo_root()
    for rel in (
        "src/a4b/verification.py",
        "src/a4b/claims_hash.py",
        "src/a4b/yaml_bounds.py",
    ):
        p = root / rel
        if p.is_file() and not p.is_symlink():
            raw = p.read_bytes()
            h.update(rel.encode("utf-8") + b"\0" + str(len(raw)).encode("ascii") + b"\0")
            h.update(raw)
    return h.hexdigest()


def _verif_cache_key(
    env_digest: str,
    paper_id: str,
    access_status: str,
    v_raw: bytes,
    claims_raw: bytes | None,
) -> str:
    import hashlib

    h = hashlib.sha256()
    h.update(env_digest.encode("ascii"))
    h.update(b"\0" + paper_id.encode("utf-8") + b"\0" + access_status.encode("utf-8") + b"\0")
    h.update(str(len(v_raw)).encode("ascii") + b"\0")
    h.update(v_raw)
    if claims_raw is None:
        h.update(b"\0N\0")
    else:
        h.update(b"\0C" + str(len(claims_raw)).encode("ascii") + b"\0")
        h.update(claims_raw)
    return h.hexdigest()


def resolve_papers_verification_statuses(
    papers_root: str | Path | None,
    entries: list[dict[str, Any]] | None = None,
    *,
    verifications_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
    only_dirs: set[Path] | None = None,
    history_cache: dict[Path, Any] | None = None,
    verdicts_by_paper: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
    confirmations_by_paper: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
    access_statuses: dict[str, str] | None = None,
    loaded_verifications_out: dict[tuple[str, str, str, str | None], dict[str, Any] | None] | None = None,
    cache_dir: str | Path | None = None,
) -> dict[str, str]:
    """Compute `{qualified_claim_id: verification_status}` from system artifacts, reviews, and hash confirmations."""
    from a4b.confirmations import paper_confirmation_verdicts

    statuses: dict[str, str] = {}
    root_path = Path(papers_root) if papers_root is not None else None
    if root_path is not None and root_path.is_dir():
        vdir = resolve_verifications_dir(root_path, verifications_dir=verifications_dir, repo_root=repo_root)
        if verdicts_by_paper is None:
            verdicts_by_paper = paper_claim_verdicts(
                root_path,
                only_dirs=only_dirs,
                invalid_reviews=[],
                history_cache=history_cache,
            )
        if confirmations_by_paper is None:
            confirmations_by_paper = paper_confirmation_verdicts(
                root_path,
                only_dirs=only_dirs,
                invalid_confirmations=[],
            )
    else:
        vdir = Path(verifications_dir) if verifications_dir is not None else (
            Path(repo_root) / TRUSTED_VERIFICATIONS_DIRNAME if repo_root is not None else None
        )
        verdicts_by_paper = verdicts_by_paper or {}
        confirmations_by_paper = confirmations_by_paper or {}

    combined_verdicts = _merge_verdicts_by_paper(verdicts_by_paper, confirmations_by_paper)

    if entries is not None:
        vdir_str = str(vdir) if vdir is not None else None
        seen_machine: dict[tuple[str, str | None, str], set[str]] = {}
        build_cache: Any = None
        verif_env_digest: str | None = None
        used_verif_keys: set[str] = set()
        verif_to_store: list[tuple[str, Any]] = []
        cached_verif_map: dict[str, Any] = {}
        pending_plans: dict[tuple[str, str | None, str], tuple[str, list[str], Path | None, str, str | None, bytes | None, bytes | None]] = {}

        if cache_dir is not None and vdir is not None:
            from a4b._build_cache import BuildCache

            build_cache = BuildCache(cache_dir)
            verif_env_digest = _verif_cache_env_digest(Path(repo_root) if repo_root is not None else None)
            build_cache.ensure_namespace_digest("verif_state", verif_env_digest)

        try:
            # First pass: read raw bytes only for unique entries when cache is enabled so we batch SQLite lookups.
            if build_cache is not None and vdir is not None and verif_env_digest is not None:
                vdir_path = Path(vdir)
                lookup_keys: list[str] = []
                for entry in entries:
                    paper_id, _qids, pdir = _entry_claim_ids(entry)
                    if not paper_id:
                        continue
                    access_status = _entry_access_status(
                        pdir, entry, paper_id=paper_id, access_statuses=access_statuses
                    )
                    ck = (paper_id, str(pdir) if pdir is not None else None, access_status)
                    if ck in pending_plans:
                        continue
                    if not isinstance(paper_id, str) or not _SAFE_PAPER_ID_RE.fullmatch(paper_id):
                        pending_plans[ck] = (paper_id, [], pdir, access_status, None, None, None)
                        continue
                    if vdir_path.is_symlink():
                        raise ValueError(f"verifications_dir must not be a symbolic link: {vdir_path}")
                    vpath = vdir_path / f"{paper_id}.claims.json"
                    if vpath.is_symlink():
                        raise ValueError(f"verification artifact must not be a symbolic link: {vpath}")
                    if not vpath.exists():
                        pending_plans[ck] = (paper_id, [], pdir, access_status, None, None, None)
                        continue
                    v_raw = read_regular_file(vpath, max_bytes=MAX_VERIFICATION_JSON_BYTES)
                    claims_raw_val: bytes | None = None
                    if pdir is not None:
                        cpath = pdir / "claims.yaml"
                        if cpath.is_file() and not cpath.is_symlink():
                            claims_raw_val = read_regular_file(cpath, max_bytes=5_000_000)
                    v_ck = _verif_cache_key(verif_env_digest, paper_id, access_status, v_raw, claims_raw_val)
                    pending_plans[ck] = (paper_id, [], pdir, access_status, v_ck, v_raw, claims_raw_val)
                    lookup_keys.append(v_ck)
                if lookup_keys:
                    cached_verif_map = build_cache.get_many_json("verif_state", lookup_keys)

            for entry in entries:
                paper_id, qids, pdir = _entry_claim_ids(entry)
                if not paper_id:
                    continue
                access_status = _entry_access_status(
                    pdir, entry, paper_id=paper_id, access_statuses=access_statuses
                )
                cache_key = (paper_id, str(pdir) if pdir is not None else None, access_status)
                machine_set = seen_machine.get(cache_key)
                if machine_set is None:
                    if vdir is not None:
                        plan = pending_plans.get(cache_key)
                        if plan is not None and plan[4] is not None:
                            v_ck = plan[4]
                            cached_loaded = cached_verif_map.get(v_ck)
                            if isinstance(cached_loaded, dict) and cached_loaded.get("paper_id") == paper_id:
                                loaded = {
                                    **cached_loaded,
                                    "machine_verified": set(cached_loaded.get("machine_verified") or ()),
                                }
                                used_verif_keys.add(v_ck)
                            else:
                                loaded = load_claim_verifications(
                                    paper_id, vdir, claims_raw=plan[6], access_status=access_status
                                )
                                if loaded is not None:
                                    verif_to_store.append(
                                        (
                                            v_ck,
                                            {
                                                **loaded,
                                                "machine_verified": sorted(loaded["machine_verified"]),
                                            },
                                        )
                                    )
                                    used_verif_keys.add(v_ck)
                        elif plan is not None and plan[4] is None:
                            loaded = None
                        else:
                            vpath = Path(vdir) / f"{paper_id}.claims.json"
                            if not Path(vdir).is_symlink() and not vpath.exists() and not vpath.is_symlink():
                                loaded = None
                            else:
                                claims_raw: bytes | None = None
                                if pdir is not None:
                                    cpath = pdir / "claims.yaml"
                                    if cpath.is_file() and not cpath.is_symlink():
                                        claims_raw = read_regular_file(cpath, max_bytes=5_000_000)
                                loaded = load_claim_verifications(
                                    paper_id, vdir, claims_raw=claims_raw, access_status=access_status
                                )
                        if loaded_verifications_out is not None and vdir_str is not None:
                            loaded_verifications_out[
                                (paper_id, str(pdir) if pdir is not None else "", vdir_str, access_status or None)
                            ] = loaded
                        machine_set = loaded["machine_verified"] if loaded is not None else set()
                    else:
                        machine_set = set()
                    seen_machine[cache_key] = machine_set
                paper_verdicts = combined_verdicts.get(paper_id, {})
                for qid in qids:
                    statuses[qid] = derive_claim_verification_status(
                        machine_verified=qid in machine_set,
                        verdicts=paper_verdicts.get(qid, []),
                    )

            if build_cache is not None:
                if verif_to_store:
                    build_cache.put_many_json("verif_state", verif_to_store)
                if used_verif_keys and only_dirs is None:
                    build_cache.prune("verif_state", used_verif_keys)
        finally:
            if build_cache is not None:
                build_cache.close()
        return statuses

    if root_path is None or not root_path.is_dir():
        return statuses

    from a4b.schema_v02 import safe_yaml_load

    resolved_root = root_path.resolve()
    if only_dirs is not None:
        claims_paths = sorted(
            pdir / "claims.yaml"
            for pdir in only_dirs
            if pdir.resolve().is_relative_to(resolved_root)
            and (pdir / "claims.yaml").is_file()
            and not (pdir / "claims.yaml").is_symlink()
        )
    else:
        claims_paths = sorted(root_path.rglob("claims.yaml"))
    for cpath in claims_paths:
        if cpath.is_symlink() or not cpath.is_file():
            continue
        pdir = cpath.parent
        if only_dirs is not None and pdir.resolve() not in only_dirs:
            continue
        claims_raw = read_regular_file(cpath, max_bytes=5_000_000)
        cdoc = safe_yaml_load(claims_raw.decode("utf-8"))
        if not isinstance(cdoc, dict):
            continue
        paper_id = str(cdoc.get("paper_id") or pdir.name)
        access_status = _entry_access_status(pdir)
        if access_status is None:
            access_status = ""
        machine_set = (
            read_machine_verifications(paper_id, vdir, claims_raw=claims_raw, access_status=access_status)
            if vdir is not None
            else set()
        )
        paper_verdicts = combined_verdicts.get(paper_id, {})
        for cl in cdoc.get("claims") or []:
            if not isinstance(cl, dict) or not isinstance(cl.get("claim_id"), str) or not cl["claim_id"]:
                continue
            qid = qualified_id(paper_id, cl["claim_id"])
            statuses[qid] = derive_claim_verification_status(
                machine_verified=qid in machine_set,
                verdicts=paper_verdicts.get(qid, []),
            )
    return statuses
