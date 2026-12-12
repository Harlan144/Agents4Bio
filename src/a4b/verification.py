"""System-set claim verification status derivation and trusted storage (KAN-103)."""

from __future__ import annotations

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


def write_claim_verifications(
    entry_dir: str | Path,
    verifications_dir: str | Path,
    statuses: dict[str, str],
    *,
    text_source: str,
    paper_source: str,
    identity: str,
) -> Path:
    """Persist machine grounding statuses outside contributor-editable `papers/`."""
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

    payload: dict[str, Any] = {
        "schema_version": VERIFICATION_SCHEMA_VERSION,
        "paper_id": paper_id,
        "claims_content_sha256": content_sha,
        "access_status": paper_doc.get("access_status"),
        "text_source": text_source,
        "paper_source": paper_source,
        "identity": identity,
        "claims": claims_payload,
    }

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


def read_machine_verifications(
    paper_id: str,
    verifications_dir: Path,
    *,
    claims_raw: bytes | None = None,
    access_status: str | None = None,
) -> set[str]:
    """Return qualified claim IDs marked `machine_verified` in `<verifications_dir>/<paper_id>.claims.json`."""
    if not _SAFE_PAPER_ID_RE.fullmatch(paper_id):
        return set()
    if verifications_dir.is_symlink():
        raise ValueError(f"verifications_dir must not be a symbolic link: {verifications_dir}")
    path = verifications_dir / f"{paper_id}.claims.json"
    try:
        raw = read_regular_file(
            path,
            max_bytes=MAX_VERIFICATION_JSON_BYTES,
            symlink_error=lambda: ValueError(f"verification artifact must not be a symbolic link: {path}"),
            non_regular_error=lambda _st: ValueError(f"verification artifact is not a regular file: {path}"),
            size_error=lambda _sz: ValueError(f"verification artifact exceeds {MAX_VERIFICATION_JSON_BYTES} bytes: {path}"),
        )
    except FileNotFoundError:
        return set()
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"{path}: verification artifact must be a JSON object")
    if doc.get("schema_version") != VERIFICATION_SCHEMA_VERSION:
        raise ValueError(f"{path}: unexpected schema_version {doc.get('schema_version')!r}")
    if doc.get("paper_id") != paper_id:
        raise ValueError(f"{path}: paper_id {doc.get('paper_id')!r} does not match {paper_id!r}")

    expected_hash = doc.get("claims_content_sha256")
    if not isinstance(expected_hash, str) or not _HEX64_RE.fullmatch(expected_hash):
        raise ValueError(f"{path}: missing or invalid claims_content_sha256")
    if claims_raw is None:
        return set()
    current_hash = _claims_content_digest(claims_raw)
    if current_hash is None or current_hash != expected_hash:
        return set()

    doc_access = doc.get("access_status")
    if "access_status" in doc and doc_access not in (_OPEN_ACCESS, _NO_REUSE_ACCESS):
        return set()
    if access_status is not None:
        if access_status not in (_OPEN_ACCESS, _NO_REUSE_ACCESS) or doc_access != access_status:
            return set()

    claims_map = doc.get("claims")
    if not isinstance(claims_map, dict):
        raise ValueError(f"{path}: claims must be an object")

    verified: set[str] = set()
    for cid, rec in claims_map.items():
        if not isinstance(cid, str) or not cid:
            raise ValueError(f"{path}: invalid claim key {cid!r}")
        if isinstance(rec, str):
            st = rec
        elif isinstance(rec, dict):
            st = rec.get("status")
        else:
            raise ValueError(f"{path}: invalid claim record for {cid!r}")
        if st not in VERIFICATION_STATUSES:
            raise ValueError(f"{path}: invalid status {st!r} for {cid!r}")
        if st == "machine_verified":
            verified.add(qualified_id(paper_id, cid))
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
    1. `disputed`: any validated review (current, or stale unless the claim changed and a current
       plant-catching review supports it without dispute) records `conflicts`, `overclaim: true`,
       or `data_supports: 'no'`.
    2. `reader_verified`: absent dispute, at least one current plant-catching validated review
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

    - Current reviews that caught their planted check contribute all supporting (`agrees`,
      `different_form`) and disputing verdicts on real claims.
    - Current reviews that missed their planted check contribute only disputing verdicts (never
      `reader_verified`, and never clearing a stale dispute).
    - Stale reviews never contribute `agrees` or `different_form`. Their disputing verdicts are
      kept on unchanged claims, and on edited claims unless a current plant-catching review
      explicitly supports the claim (`agrees` or `different_form`) without disputing it.
    """
    by_paper = out if out is not None else {}
    current_supported: set[tuple[str, str]] = set()
    edited_stale_disputes: list[tuple[str, str, dict[str, Any]]] = []

    for review in accepted:
        paper_id = str(review.doc.get("paper_id") or review.paper_dir.name)
        paper_claims = by_paper.setdefault(paper_id, {})
        caught_plant = getattr(review, "caught_plant", False)
        unchanged = getattr(review, "unchanged_ids", frozenset())
        for v in review.doc["verdicts"]:
            cid = v["claim_id"]
            if cid not in review.real_ids:
                continue
            qid = qualified_id(paper_id, cid)
            disputed = _is_disputed_verdict(v)
            if review.current:
                if disputed:
                    paper_claims.setdefault(qid, []).append(v)
                elif caught_plant and v.get("verdict") in ("agrees", "different_form"):
                    paper_claims.setdefault(qid, []).append(v)
                    current_supported.add((paper_id, qid))
            else:
                if not disputed:
                    continue
                if cid in unchanged:
                    paper_claims.setdefault(qid, []).append(v)
                else:
                    edited_stale_disputes.append((paper_id, qid, v))

    for paper_id, qid, v in edited_stale_disputes:
        if (paper_id, qid) not in current_supported:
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
        for entry in entries:
            paper_id, qids, pdir = _entry_claim_ids(entry)
            if not paper_id:
                continue
            claims_raw: bytes | None = None
            if pdir is not None:
                cpath = pdir / "claims.yaml"
                if cpath.is_file() and not cpath.is_symlink():
                    claims_raw = read_regular_file(cpath, max_bytes=5_000_000)
            access_status = _entry_access_status(
                pdir, entry, paper_id=paper_id, access_statuses=access_statuses
            )
            machine_set = (
                read_machine_verifications(paper_id, vdir, claims_raw=claims_raw, access_status=access_status)
                if vdir is not None
                else set()
            )
            paper_verdicts = combined_verdicts.get(paper_id, {})
            for qid in qids:
                statuses[qid] = derive_claim_verification_status(
                    machine_verified=qid in machine_set,
                    verdicts=paper_verdicts.get(qid, []),
                )
        return statuses

    if root_path is None or not root_path.is_dir():
        return statuses

    from a4b.schema_v02 import safe_yaml_load

    for cpath in sorted(root_path.rglob("claims.yaml")):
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
