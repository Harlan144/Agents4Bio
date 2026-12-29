"""Second-reader hash confirmation for paywalled and non-reuse claims (KAN-104).

A paywalled (`closed_access`) or non-reuse (`free_to_read_no_reuse`) entry stores
only `sentence_sha256` and `short_anchor` (never quotes). To confirm claims
without ever committing paper text, a second contributor reads their own lawful
copy of the paper, normalizes each sentence under the canonical PDF-vs-HTML rule
(`a4b.grounding.canonical_sentence_sha256`), and records their hash + short anchor
in `confirmations/<lowercase_login>.yaml`.

Security & identity invariants (matching KAN-216 / KAN-246 / KAN-268 / KAN-103):
- Self-confirmation (matching `provenance.contributor` login or `contributor_id` /
  `data.yaml` `provenance.contributor_id`) is rejected cleanly.
- Confirmation records never store a `quote` field and every `short_anchor` is at
  most `MAX_ANCHOR_WORDS` (8) words.
- Every confirmation task includes a deterministic planted decoy claim when one
  can be constructed; confirming the planted decoy or having no plant candidate
  blocks `reader_verified`.
- Matching hashes from an independent reader yield `reader_verified`; mismatched
  hashes or `rejected_not_asserted` yield `disputed`; unconfirmed claims stay
  explicitly `unverified`.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import tempfile
from typing import Any

import jsonschema
import yaml

from a4b._common import read_regular_file
from a4b.charset import scan_bytes, scan_parsed_values
from a4b.claims_hash import (
    ClaimsHashError,
    claims_content_sha256,
    claims_doc_is_current as _confirmation_is_current,
)
from a4b.contributors import _entry_contributor_key, _normalise_contributor_name
from a4b.grounding import (
    MAX_ANCHOR_WORDS,
    canonical_sentence_sha256,
    canonical_short_anchor,
    normalize_text,
    sentence_sha256,
    sentence_short_anchor,
)
from a4b.registry import find_repo_root
from a4b.schema_v02 import qualified_id
from a4b.yaml_bounds import BoundedSafeLoader

CONFIRMATION_SCHEMA_VERSION = "confirmation-0.1"
CONFIRMATIONS_DIRNAME = "confirmations"
CONFIRMATION_SAMPLE_SIZE = 10
MAX_CONFIRMATION_YAML_BYTES = 64 * 1024
MAX_CLAIMS_YAML_BYTES = 2 * 1024 * 1024
MAX_PAPER_YAML_BYTES = 64 * 1024
MAX_DATA_YAML_BYTES = 256 * 1024
EMPTY_SENTENCE_SHA256 = sentence_sha256("")
_GITHUB_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

_PLANT_FLIPS: tuple[tuple[str, dict[str, str]], ...] = (
    ("direction", {"increase": "decrease", "decrease": "increase", "present": "absent", "absent": "present"}),
    ("significance", {"significant": "not_significant", "not_significant": "significant"}),
    (
        "predicate",
        {
            "increases": "decreases",
            "decreases": "increases",
            "positively_associated_with": "negatively_associated_with",
            "negatively_associated_with": "positively_associated_with",
        },
    ),
    ("comparison_outcome", {"outperforms": "underperforms", "underperforms": "outperforms"}),
)


class ConfirmationError(ValueError):
    """A confirmation record or its parent paper entry is invalid or unreadable."""


class SelfConfirmationError(ConfirmationError):
    """Raised when the paper's own contributor attempts to confirm their own claims."""


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _schema(repo_root: Path | None = None) -> dict[str, Any]:
    root = Path(repo_root) if repo_root is not None else find_repo_root()
    path = root / "schema" / "confirmation_v0.1" / "confirmation.schema.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _validate_schema(doc: Any, *, repo_root: Path | None = None) -> list[str]:
    validator = jsonschema.Draft202012Validator(_schema(repo_root))
    errs = sorted(validator.iter_errors(doc), key=lambda e: list(e.path))
    out: list[str] = []
    for err in errs:
        loc = ".".join(str(p) for p in err.path) or "$"
        out.append(f"{loc}: {err.message}")
    return out


def _read_regular_bytes(path: Path, max_bytes: int, label: str) -> bytes:
    try:
        return read_regular_file(path, max_bytes=max_bytes)
    except (ValueError, OSError) as exc:
        raise ConfirmationError(f"{label}: {exc}") from exc


def _load_yaml(path: Path, max_bytes: int) -> tuple[bytes, Any]:
    raw = _read_regular_bytes(path, max_bytes, path.name)
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=BoundedSafeLoader)
    except (UnicodeDecodeError, yaml.YAMLError, ValueError, RecursionError) as exc:
        raise ConfirmationError(f"{path}: {exc}") from exc
    return raw, doc


def _claim_ids_of(claims_doc: Any) -> list[str]:
    claims = claims_doc.get("claims") if isinstance(claims_doc, dict) else None
    if not isinstance(claims, list) or not claims:
        raise ConfirmationError("claims.yaml has no non-empty claims list")
    ids = [c.get("claim_id") for c in claims if isinstance(c, dict)]
    if len(ids) != len(claims) or not all(isinstance(cid, str) and cid for cid in ids):
        raise ConfirmationError("claims.yaml has a claim without a claim_id")
    return list(dict.fromkeys(ids))


def confirmation_sample(paper_id: str, reviewer_id: int, claim_ids: list[str]) -> list[str]:
    """Deterministic sample of up to `CONFIRMATION_SAMPLE_SIZE` claim IDs for a second reader."""
    ordered = sorted(claim_ids, key=lambda c: _digest(f"{paper_id}:{reviewer_id}:{c}"))
    return ordered[: min(CONFIRMATION_SAMPLE_SIZE, len(ordered))]


def confirmation_planted_check(
    paper_id: str,
    reviewer_id: int,
    claims: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Return a deterministic flipped decoy claim with an unused `claim_id`, or None."""
    for field, flip in _PLANT_FLIPS:
        candidates = [c for c in claims if isinstance(c, dict) and c.get(field) in flip]
        if candidates:
            break
    else:
        return None
    chosen = min(candidates, key=lambda c: _digest(f"confirm-plant:{paper_id}:{reviewer_id}:{c['claim_id']}"))
    ids = {c.get("claim_id") for c in claims if isinstance(c, dict)}
    numbers = [
        int(m.group(1))
        for cid in ids
        if isinstance(cid, str) and (m := re.fullmatch(re.escape(paper_id) + r"\.c(\d{2})", cid))
    ]
    if numbers and max(numbers) < 99:
        new_id = f"{paper_id}.c{max(numbers) + 1:02d}"
    else:
        new_id = f"{paper_id}.c" + _digest(f"confirm-plant-id:{paper_id}:{reviewer_id}")[:4]
    while new_id in ids:
        new_id = f"{new_id}_d"
    return {**chosen, "claim_id": new_id, field: flip[chosen[field]]}


def confirmation_task(
    paper_id: str,
    reviewer_id: int,
    claims: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Sampled claims plus the unmarked planted decoy claim in deterministic order."""
    by_id = {c["claim_id"]: c for c in claims if isinstance(c, dict)}
    task = [by_id[cid] for cid in confirmation_sample(paper_id, reviewer_id, list(by_id))]
    plant = confirmation_planted_check(paper_id, reviewer_id, claims)
    if plant is not None:
        task.append(plant)
    return sorted(task, key=lambda c: _digest(f"confirm-order:{paper_id}:{reviewer_id}:{c['claim_id']}"))


def _strip_claim_locators(claim: dict[str, Any]) -> dict[str, Any]:
    """Remove quote, sentence_sha256, and short_anchor so second readers must read the paper."""
    stripped = dict(claim)
    loc = stripped.get("locator")
    if isinstance(loc, dict):
        stripped["locator"] = {
            k: v for k, v in loc.items() if k not in ("quote", "sentence_sha256", "short_anchor")
        }
    return stripped


def sample_confirmation_claims(paper_dir: Path, reviewer_id: int) -> list[dict[str, Any]]:
    """Return the claims `reviewer_id` must confirm in `paper_dir`, stripped of quotes and hashes."""
    pdir = Path(paper_dir)
    _, claims_doc = _load_yaml(pdir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
    _claim_ids_of(claims_doc)
    _, paper_doc = _load_yaml(pdir / "paper.yaml", MAX_PAPER_YAML_BYTES)
    paper_id = str((paper_doc or {}).get("paper_id") or pdir.resolve().name)
    return [_strip_claim_locators(c) for c in confirmation_task(paper_id, reviewer_id, claims_doc["claims"])]


def _paper_contributors(
    paper_dir: Path,
    *,
    contributor_id: int | None = None,
    allow_no_login: bool = False,
) -> tuple[set[str], set[int]]:
    """Return `(known_lower_logins, known_contributor_ids)` for the paper's original contributor."""
    _, paper = _load_yaml(paper_dir / "paper.yaml", MAX_PAPER_YAML_BYTES)
    if not isinstance(paper, dict):
        raise ConfirmationError(f"{paper_dir / 'paper.yaml'}: not a mapping")
    login = _entry_contributor_key({"dir": str(paper_dir), "paper_id": paper.get("paper_id") or paper_dir.name, "paper": paper})
    if not login and not allow_no_login:
        raise ConfirmationError(f"{paper_dir / 'paper.yaml'}: no provenance.contributor")

    logins: set[str] = set()
    if login:
        logins.add(login.lower())

    ids: set[int] = set()
    if isinstance(contributor_id, int) and not isinstance(contributor_id, bool):
        ids.add(contributor_id)

    data_path = paper_dir / "data.yaml"
    if data_path.is_symlink():
        raise ConfirmationError(f"{data_path}: must not be a symbolic link")
    if data_path.exists():
        _, data_doc = _load_yaml(data_path, MAX_DATA_YAML_BYTES)
        dprov = data_doc.get("provenance") if isinstance(data_doc, dict) else None
        if isinstance(dprov, dict):
            d_login = _normalise_contributor_name(dprov.get("contributor"), str(data_path))
            if d_login:
                logins.add(d_login.lower())
            d_id = dprov.get("contributor_id")
            if isinstance(d_id, int) and not isinstance(d_id, bool):
                ids.add(d_id)
    return logins, ids


def ensure_not_self_confirmation(
    paper_dir: Path,
    reviewer: str,
    reviewer_id: int,
    *,
    contributor_id: int | None = None,
    allow_no_login: bool = False,
) -> None:
    """Raise `SelfConfirmationError` if `reviewer` or `reviewer_id` matches the paper's contributor."""
    if not isinstance(reviewer, str) or not _GITHUB_LOGIN_RE.fullmatch(reviewer):
        raise ConfirmationError(f"reviewer {reviewer!r} is not a valid GitHub login")
    if not isinstance(reviewer_id, int) or isinstance(reviewer_id, bool) or reviewer_id < 1:
        raise ConfirmationError(f"reviewer_id {reviewer_id!r} must be a positive integer")
    logins, ids = _paper_contributors(paper_dir, contributor_id=contributor_id, allow_no_login=allow_no_login)
    if reviewer.lower() in logins:
        raise SelfConfirmationError(
            f"self-confirmation rejected: reviewer {reviewer!r} is the paper's contributor"
        )
    if reviewer_id in ids:
        raise SelfConfirmationError(
            f"self-confirmation rejected: reviewer_id {reviewer_id} is the paper's contributor"
        )


def _check_anchor_and_hash_rules(
    items: list[dict[str, Any]],
    problems: list[str],
) -> None:
    anchors_by_sha: dict[str, str] = {}
    for item in items:
        cid = item["claim_id"]
        status = item.get("status", "confirmed")
        sha = (item.get("sentence_sha256") or "").strip().lower()
        anchor = item.get("short_anchor") or ""
        if status != "confirmed" and ("sentence_sha256" in item or "short_anchor" in item):
            problems.append(f"{cid}: status {status!r} must not include sentence_sha256 or short_anchor")
        if sha and sha == EMPTY_SENTENCE_SHA256:
            problems.append(f"{cid}: sentence_sha256 is the fingerprint of an empty sentence")
        if anchor and len(anchor.split()) > MAX_ANCHOR_WORDS:
            problems.append(f"{cid}: short_anchor holds at most {MAX_ANCHOR_WORDS} words")
        if status == "confirmed":
            norm_anchor = normalize_text(anchor).lower()
            if sha and anchors_by_sha.setdefault(sha, norm_anchor) != norm_anchor:
                problems.append(f"{cid}: items sharing sentence_sha256 {sha[:12]}... must share one short_anchor")


def check_confirmation(
    paper_dir: Path,
    confirmation_path: Path,
    *,
    contributor_id: int | None = None,
    allow_no_login: bool = False,
    require_task_coverage: bool = True,
    repo_root: Path | None = None,
) -> list[str]:
    """Validate a `confirmations/<login>.yaml` file; return problem messages (empty means passed)."""
    pdir = Path(paper_dir)
    cpath = Path(confirmation_path)
    cdir = pdir / CONFIRMATIONS_DIRNAME
    if cdir.is_symlink():
        return [f"{cdir}: confirmations directory must not be a symbolic link"]
    if cdir.exists() and not cdir.is_dir():
        return [f"{cdir}: confirmations must be a directory"]
    if cpath.parent.is_symlink():
        return [f"{cpath.parent}: confirmations directory must not be a symbolic link"]
    try:
        raw = _read_regular_bytes(cpath, MAX_CONFIRMATION_YAML_BYTES, cpath.name)
    except ConfirmationError as exc:
        return [str(exc)]
    if char_problems := scan_bytes(str(cpath), raw):
        return char_problems
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=BoundedSafeLoader)
    except (UnicodeDecodeError, yaml.YAMLError, ValueError, RecursionError) as exc:
        return [f"{cpath}: {exc}"]
    if value_problems := scan_parsed_values(doc, str(cpath)):
        return value_problems
    schema_problems = [f"confirmation {err}" for err in _validate_schema(doc, repo_root=repo_root)]
    if schema_problems:
        return schema_problems

    problems: list[str] = []
    prov = doc["provenance"]
    try:
        datetime.date.fromisoformat(prov["confirmed_at"])
    except ValueError:
        problems.append(f"confirmed_at {prov['confirmed_at']!r} is not a calendar date")
    if cpath.resolve().parent != (pdir / CONFIRMATIONS_DIRNAME).resolve():
        problems.append(
            f"confirmation file must be in {pdir.name}/{CONFIRMATIONS_DIRNAME}/, not {cpath.resolve().parent.name}/"
        )
    expected_name = prov["reviewer"].lower() + ".yaml"
    if cpath.name != expected_name:
        problems.append(f"file name {cpath.name!r} must be {expected_name!r}")

    try:
        _, paper_doc = _load_yaml(pdir / "paper.yaml", MAX_PAPER_YAML_BYTES)
        paper_id = str((paper_doc or {}).get("paper_id") or pdir.resolve().name)
        claims_raw, claims_doc = _load_yaml(pdir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
        _claim_ids_of(claims_doc)
    except ConfirmationError as exc:
        return [*problems, str(exc)]

    if doc["paper_id"] != paper_id:
        problems.append(f"paper_id {doc['paper_id']!r} does not match {paper_id!r}")
    if pdir.resolve().parent.parent.name == "papers" and doc["paper_id"] != pdir.resolve().name:
        problems.append(f"paper_id {doc['paper_id']!r} does not match folder {pdir.resolve().name!r}")

    if "claims_content_sha256" in doc:
        try:
            expected_content = claims_content_sha256(claims_raw)
        except ClaimsHashError as exc:
            problems.append(f"claims_content_sha256 cannot be checked: {exc}")
        else:
            if doc["claims_content_sha256"] != expected_content:
                problems.append("claims_content_sha256 does not match the content of claims.yaml")
    elif doc["claims_sha256"] != hashlib.sha256(claims_raw).hexdigest():
        problems.append("claims_sha256 does not match claims.yaml")

    try:
        ensure_not_self_confirmation(
            pdir,
            prov["reviewer"],
            prov["reviewer_id"],
            contributor_id=contributor_id,
            allow_no_login=allow_no_login,
        )
    except ConfirmationError as exc:
        problems.append(str(exc))

    given = [item["claim_id"] for item in doc["confirmations"]]
    for cid in sorted({c for c in given if given.count(c) > 1}):
        problems.append(f"claim_id {cid!r} appears more than once")

    _check_anchor_and_hash_rules(doc["confirmations"], problems)

    if require_task_coverage:
        want = [c["claim_id"] for c in confirmation_task(paper_id, prov["reviewer_id"], claims_doc["claims"])]
        if set(given) != set(want):
            problems.append(
                f"confirmations must cover the sample: missing {sorted(set(want) - set(given))}, "
                f"extra {sorted(set(given) - set(want))}"
            )

    # Refuse duplicate reviewer_id across sibling confirmation files in the same folder
    cdir = pdir / CONFIRMATIONS_DIRNAME
    if cdir.is_dir() and not cdir.is_symlink():
        for sibling in sorted(cdir.iterdir()):
            if sibling.resolve() == cpath.resolve() or sibling.suffix != ".yaml":
                continue
            if sibling.is_symlink() or not sibling.is_file():
                continue
            try:
                _, sdoc = _load_yaml(sibling, MAX_CONFIRMATION_YAML_BYTES)
            except ConfirmationError:
                continue
            sprov = sdoc.get("provenance") if isinstance(sdoc, dict) else None
            if isinstance(sprov, dict) and sprov.get("reviewer_id") == prov["reviewer_id"]:
                problems.append(
                    f"duplicate reviewer_id {prov['reviewer_id']} already confirmed in {sibling.name}"
                )

    return problems


def _expected_sha_map(claims: list[dict[str, Any]]) -> dict[str, str]:
    return {
        c["claim_id"]: ((c.get("locator") or {}).get("sentence_sha256", "").strip().lower())
        for c in claims
        if isinstance(c, dict) and isinstance(c.get("claim_id"), str)
    }


def _claims_at_confirmation_adds(
    paper_dir: Path,
    filename: str,
    key: str,
) -> tuple[bytes, Any] | None:
    from a4b.reviews import _cat_file_batch, _git_stdout, _has_content, _parse_claims

    safe_rel = f"{CONFIRMATIONS_DIRNAME}/{filename}"
    out = _git_stdout(
        paper_dir,
        "log",
        "--follow",
        "-M100%",
        "--diff-filter=A",
        "--format=@%H",
        "--name-only",
        "--",
        safe_rel,
    )
    if not out:
        return None
    specs: list[str] = []
    commit = ""
    for line in out.decode("ascii", "replace").splitlines():
        if line.startswith("@"):
            commit = line[1:]
        elif line and re.fullmatch(r"[0-9a-f]{40,64}", commit) and line.endswith(f"/{safe_rel}"):
            specs.append(f"{commit}:{(PurePosixPath(line).parent.parent / 'claims.yaml').as_posix()}")
    if not specs:
        return None
    raw_sha, _, content = key.partition(":")
    hit: list[tuple[bytes, Any]] = []

    def on_blob(_idx: int, raw: bytes | None) -> bool:
        if raw is None or hit:
            return False
        matched = _has_content(raw, content) if content else hashlib.sha256(raw).hexdigest() == raw_sha
        if matched:
            parsed = _parse_claims(raw)
            if parsed is not None:
                hit.append((raw, parsed))
                return True
        return False

    _cat_file_batch(paper_dir, specs, on_blob)
    return hit[0] if hit else None


def _resolve_stale_confirmation_claims(
    paper_dir: Path,
    doc: dict[str, Any],
    filename: str,
    history_cache: dict[Path, dict[str, tuple[bytes, Any] | None]] | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Recover the claims.yaml version a stale confirmation was filed against, when in git history."""
    from a4b.reviews import _git_stdout, _has_content, _require_full_history, _review_key, claims_versions_from_git

    if _git_stdout(paper_dir, "rev-parse", "--git-dir") is None:
        return None, False
    claims_log = _git_stdout(paper_dir, "log", "-n", "1", "--format=%H", "--", "claims.yaml")
    if not claims_log or not claims_log.strip():
        return None, False

    _require_full_history(paper_dir)
    key = _review_key(doc)
    p_resolved = paper_dir.resolve()
    cached = history_cache.get(p_resolved) if history_cache is not None else None
    if cached is not None and key in cached:
        hit = cached[key]
        return (hit[1] if hit is not None else None), True

    hit = _claims_at_confirmation_adds(paper_dir, filename, key)
    if hit is None:
        raw_sha, _, content = key.partition(":")
        found, _ = claims_versions_from_git(paper_dir, {raw_sha})
        cand = found.get(raw_sha)
        if cand is not None and (not content or _has_content(cand[0], content)):
            hit = cand
    if history_cache is not None:
        history_cache.setdefault(p_resolved, {})[key] = hit
    return (hit[1] if hit is not None else None), True


def _collect_paper_confirmations(
    paper_dir: Path,
    paths: list[Path],
    *,
    claims_raw: bytes,
    claims_doc: dict[str, Any],
    paper_id: str,
    contributor_id: int | None = None,
    check_plant: bool = True,
    require_task_coverage: bool = True,
    history_cache: dict[Path, dict[str, tuple[bytes, Any] | None]] | None = None,
    relative_error_prefix: bool = False,
    repo_root: Path | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], list[tuple[Path, str]]]:
    """Validate and collect confirmation verdicts for one paper directory.

    Enforces complete sampled task coverage before minting `reader_verified` (`agrees`), and
    preserves stale `conflicts` verdicts on unchanged claims (and on edited claims until cleared by
    a fresh plant-catching full-coverage confirmation).
    """
    from a4b.reviews import _claims_canonical_by_id

    verdicts: dict[str, list[dict[str, Any]]] = {}
    errors: list[tuple[Path, str]] = []
    current_claims = claims_doc["claims"]
    current_expected = _expected_sha_map(current_claims)
    current_claim_ids = set(current_expected)
    current_canon: dict[str, str] | None = None
    current_supported: set[str] = set()
    edited_stale_disputes: list[tuple[str, dict[str, Any]]] = []

    for path in paths:
        prefix = f"{CONFIRMATIONS_DIRNAME}/{path.name}" if relative_error_prefix else str(path)
        if path.is_symlink():
            errors.append((path, f"{prefix}: must not be a symbolic link"))
            continue
        if not path.is_file() or path.suffix != ".yaml":
            errors.append((path, f"{prefix}: must be a regular .yaml file"))
            continue
        try:
            _, doc = _load_yaml(path, MAX_CONFIRMATION_YAML_BYTES)
        except ConfirmationError as exc:
            errors.append((path, str(exc)))
            continue
        if not isinstance(doc, dict):
            errors.append((path, f"{prefix}: confirmation must be a YAML mapping"))
            continue

        fresh = _confirmation_is_current(doc, claims_raw)
        problems = check_confirmation(
            paper_dir,
            path,
            contributor_id=contributor_id,
            require_task_coverage=require_task_coverage and fresh,
            repo_root=repo_root,
        )
        if not fresh:
            problems = [
                p for p in problems
                if "claims_content_sha256 does not match" not in p and "claims_sha256 does not match" not in p
            ]
        if problems:
            for p in problems:
                errors.append((path, f"{prefix}: {p}"))
            continue

        reviewer_id = doc["provenance"]["reviewer_id"]
        reviewer = doc["provenance"]["reviewer"]

        if fresh:
            want_ids = {c["claim_id"] for c in confirmation_task(paper_id, reviewer_id, current_claims)}
            given_ids = {item["claim_id"] for item in doc["confirmations"]}
            covered_sample = given_ids == want_ids
            if check_plant:
                plant = confirmation_planted_check(paper_id, reviewer_id, current_claims)
                caught_plant = (
                    plant is not None
                    and any(
                        item["claim_id"] == plant["claim_id"] and item.get("status") == "rejected_not_asserted"
                        for item in doc["confirmations"]
                    )
                )
            else:
                caught_plant = True
            for item in doc["confirmations"]:
                cid = item["claim_id"]
                if cid not in current_claim_ids:
                    continue
                qid = qualified_id(paper_id, cid)
                st = item.get("status", "confirmed")
                if st == "cannot_check":
                    continue
                if st == "rejected_not_asserted":
                    verdicts.setdefault(qid, []).append(
                        {"claim_id": cid, "verdict": "conflicts", "source": "confirmation", "reviewer": reviewer}
                    )
                    continue
                expected_sha = current_expected[cid]
                if not expected_sha:
                    continue
                given_sha = (item.get("sentence_sha256") or "").strip().lower()
                if given_sha == expected_sha:
                    if caught_plant and covered_sample:
                        verdicts.setdefault(qid, []).append(
                            {"claim_id": cid, "verdict": "agrees", "source": "confirmation", "reviewer": reviewer}
                        )
                        current_supported.add(qid)
                else:
                    verdicts.setdefault(qid, []).append(
                        {"claim_id": cid, "verdict": "conflicts", "source": "confirmation", "reviewer": reviewer}
                    )
            continue

        # Stale confirmation: never mints agrees/reader_verified; preserves conflicts per KAN-103 semantics.
        old_doc, in_git_with_history = _resolve_stale_confirmation_claims(
            paper_dir, doc, path.name, history_cache=history_cache
        )
        if in_git_with_history and old_doc is None:
            continue

        if old_doc is not None:
            try:
                _claim_ids_of(old_doc)
            except ConfirmationError:
                continue
            old_expected = _expected_sha_map(old_doc["claims"])
            old_real_ids = set(old_expected)
            old_canon = _claims_canonical_by_id(old_doc)
            if current_canon is None:
                current_canon = _claims_canonical_by_id(claims_doc)
            unchanged_ids = {
                cid for cid in old_real_ids if cid in old_canon and current_canon.get(cid) == old_canon[cid]
            }
            for item in doc["confirmations"]:
                cid = item["claim_id"]
                if cid not in old_real_ids:
                    continue
                st = item.get("status", "confirmed")
                if st == "cannot_check":
                    continue
                if st == "rejected_not_asserted":
                    is_conflict = True
                else:
                    old_sha = old_expected.get(cid, "")
                    given_sha = (item.get("sentence_sha256") or "").strip().lower()
                    is_conflict = bool(old_sha) and given_sha != old_sha
                if not is_conflict:
                    continue
                qid = qualified_id(paper_id, cid)
                verdict_entry = {"claim_id": cid, "verdict": "conflicts", "source": "confirmation", "reviewer": reviewer}
                if cid in unchanged_ids:
                    verdicts.setdefault(qid, []).append(verdict_entry)
                elif cid in current_claim_ids:
                    edited_stale_disputes.append((qid, verdict_entry))
        else:
            for item in doc["confirmations"]:
                cid = item["claim_id"]
                if cid not in current_claim_ids:
                    continue
                st = item.get("status", "confirmed")
                if st == "cannot_check":
                    continue
                if st == "rejected_not_asserted":
                    is_conflict = True
                else:
                    curr_sha = current_expected.get(cid, "")
                    given_sha = (item.get("sentence_sha256") or "").strip().lower()
                    is_conflict = bool(curr_sha) and given_sha != curr_sha
                if is_conflict:
                    qid = qualified_id(paper_id, cid)
                    edited_stale_disputes.append(
                        (qid, {"claim_id": cid, "verdict": "conflicts", "source": "confirmation", "reviewer": reviewer})
                    )

    for qid, verdict_entry in edited_stale_disputes:
        if qid not in current_supported:
            verdicts.setdefault(qid, []).append(verdict_entry)

    return verdicts, errors


def paper_confirmation_verdicts(
    papers_root: Path,
    *,
    only_dirs: set[Path] | None = None,
    invalid_confirmations: list[dict[str, str]] | None = None,
    contributor_ids: dict[str, int] | None = None,
    check_plant: bool = True,
    require_task_coverage: bool = True,
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Collect validated second-reader hash confirmation verdicts keyed by `paper_id` then qualified `claim_id`.

    - Matching normalized `sentence_sha256` from a different contributor who covered the full sample
      and caught the planted decoy contributes `verdict="agrees"` (`reader_verified`).
    - Mismatched `sentence_sha256` or `status="rejected_not_asserted"` from a different contributor
      contributes `verdict="conflicts"` (`disputed`), even when the planted check was missed or stale.
    - Stale confirmations (content hash no longer matches `claims.yaml`) never grant `reader_verified`,
      while preserving `disputed` on unchanged claims and unconfirmed edits.
    - Symlinked `confirmations/` folders, self-confirmations, and malformed files are refused
      (recorded in `invalid_confirmations` when given, else raising `ConfirmationError`).
    """
    out: dict[str, dict[str, list[dict[str, Any]]]] = {}
    root = Path(papers_root)
    if not root.is_dir():
        return out

    history_cache: dict[Path, dict[str, tuple[bytes, Any] | None]] = {}
    if only_dirs is not None:
        resolved_root = root.resolve()
        resolved_only = {Path(p).resolve() for p in only_dirs}
        seen_cdirs: set[Path] = set()
        candidates: list[Path] = []
        for resolved_pdir in resolved_only:
            if resolved_pdir.parent.parent != resolved_root:
                continue
            local_dir = root / resolved_pdir.relative_to(resolved_root)
            cdir = local_dir / CONFIRMATIONS_DIRNAME
            if cdir in seen_cdirs:
                continue
            seen_cdirs.add(cdir)
            if cdir.is_symlink() or cdir.exists():
                candidates.append(cdir)
        candidates.sort()
    else:
        resolved_only = None
        candidates = sorted(root.glob(f"*/*/{CONFIRMATIONS_DIRNAME}"))
    for cdir in candidates:
        paper_dir = cdir.parent
        if resolved_only is not None and paper_dir.resolve() not in resolved_only:
            continue
        if cdir.is_symlink():
            err = ConfirmationError(f"{cdir}: confirmations directory must not be a symbolic link")
            if invalid_confirmations is None:
                raise err
            invalid_confirmations.append({"path": str(cdir), "reason": str(err)})
            continue
        if not cdir.is_dir():
            err = ConfirmationError(f"{cdir}: confirmations must be a directory")
            if invalid_confirmations is None:
                raise err
            invalid_confirmations.append({"path": str(cdir), "reason": str(err)})
            continue
        paths = sorted(cdir.iterdir())
        if not paths:
            continue
        try:
            claims_raw, claims_doc = _load_yaml(paper_dir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
            _claim_ids_of(claims_doc)
            _, paper_doc = _load_yaml(paper_dir / "paper.yaml", MAX_PAPER_YAML_BYTES)
            paper_id = str((paper_doc or {}).get("paper_id") or paper_dir.name)
            cid_hint = (contributor_ids or {}).get(paper_id)
            verdicts, errs = _collect_paper_confirmations(
                paper_dir,
                paths,
                claims_raw=claims_raw,
                claims_doc=claims_doc,
                paper_id=paper_id,
                contributor_id=cid_hint,
                check_plant=check_plant,
                require_task_coverage=require_task_coverage,
                history_cache=history_cache,
                relative_error_prefix=False,
            )
            if verdicts:
                out[paper_id] = verdicts
            for bad_path, reason in errs:
                if invalid_confirmations is None:
                    raise ConfirmationError(reason)
                invalid_confirmations.append({"path": str(bad_path), "reason": reason})
        except ConfirmationError as exc:
            if invalid_confirmations is None:
                raise
            invalid_confirmations.append({"path": str(cdir), "reason": str(exc)})
    return out


def entry_confirmation_verdicts(
    entry_dir: Path,
    *,
    contributor_id: int | None = None,
    check_plant: bool = True,
    require_task_coverage: bool = True,
    repo_root: Path | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """Validate all `confirmations/*.yaml` inside `entry_dir` and return `(verdicts_by_qid, errors)`."""
    edir = Path(entry_dir)
    cdir = edir / CONFIRMATIONS_DIRNAME
    if cdir.is_symlink():
        return {}, [f"{cdir}: confirmations directory must not be a symbolic link"]
    if not cdir.exists():
        return {}, []
    if not cdir.is_dir():
        return {}, [f"{cdir}: confirmations must be a directory"]

    try:
        claims_raw, claims_doc = _load_yaml(edir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
        _claim_ids_of(claims_doc)
        _, paper_doc = _load_yaml(edir / "paper.yaml", MAX_PAPER_YAML_BYTES)
    except ConfirmationError as exc:
        return {}, [str(exc)]

    paper_id = str((paper_doc or {}).get("paper_id") or edir.name)
    verdicts, errs = _collect_paper_confirmations(
        edir,
        sorted(cdir.iterdir()),
        claims_raw=claims_raw,
        claims_doc=claims_doc,
        paper_id=paper_id,
        contributor_id=contributor_id,
        check_plant=check_plant,
        require_task_coverage=require_task_coverage,
        history_cache={},
        relative_error_prefix=True,
        repo_root=repo_root,
    )
    return verdicts, [reason for _, reason in errs]


def build_confirmation_record(
    paper_dir: Path,
    *,
    reviewer: str,
    reviewer_id: int,
    model: str,
    items: list[dict[str, Any]],
    confirmed_at: str | None = None,
    contributor_id: int | None = None,
    include_planted_rejection: bool = False,
) -> dict[str, Any]:
    """Build and validate a second-reader confirmation document, rejecting self-confirmation cleanly.

    Each entry in `items` may supply either:
    - `sentence` (raw text copied from PDF or HTML; normalized via `canonical_sentence_sha256` and
      `canonical_short_anchor`), OR
    - `sentence_sha256` + `short_anchor` (or `status="rejected_not_asserted"|"cannot_check"` + `note`).
    """
    pdir = Path(paper_dir)
    ensure_not_self_confirmation(pdir, reviewer, reviewer_id, contributor_id=contributor_id)

    claims_raw, claims_doc = _load_yaml(pdir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
    _claim_ids_of(claims_doc)
    _, paper_doc = _load_yaml(pdir / "paper.yaml", MAX_PAPER_YAML_BYTES)
    paper_id = str((paper_doc or {}).get("paper_id") or pdir.resolve().name)
    expected_sha_by_cid = _expected_sha_map(claims_doc["claims"])

    normalized_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for raw_item in items:
        cid = str(raw_item.get("claim_id") or "")
        if not cid:
            raise ConfirmationError("each confirmation item requires claim_id")
        if cid in seen_ids:
            raise ConfirmationError(f"duplicate claim_id {cid!r} in confirmation")
        seen_ids.add(cid)

        st = raw_item.get("status", "confirmed")
        entry: dict[str, Any] = {"claim_id": cid, "status": st}
        if st == "confirmed":
            if "sentence" in raw_item and raw_item["sentence"] is not None:
                sent = str(raw_item["sentence"])
                canon_sha = canonical_sentence_sha256(sent)
                raw_sha = sentence_sha256(sent, canonical=False)
                expected_sha = expected_sha_by_cid.get(cid, "")
                if expected_sha and canon_sha != raw_sha and expected_sha == raw_sha:
                    sha = raw_sha
                    default_anchor = sentence_short_anchor(sent)
                else:
                    sha = canon_sha
                    default_anchor = canonical_short_anchor(sent)
                anchor = str(raw_item.get("short_anchor") or default_anchor)
            else:
                sha = str(raw_item.get("sentence_sha256") or "").strip().lower()
                anchor = str(raw_item.get("short_anchor") or "").strip()
            if not _HEX64_RE.fullmatch(sha) or sha == EMPTY_SENTENCE_SHA256:
                raise ConfirmationError(f"{cid}: invalid or empty sentence_sha256")
            if not anchor or len(anchor.split()) > MAX_ANCHOR_WORDS:
                raise ConfirmationError(
                    f"{cid}: short_anchor must be 1 to {MAX_ANCHOR_WORDS} words, got {len(anchor.split())}"
                )
            entry["sentence_sha256"] = sha
            entry["short_anchor"] = anchor
        else:
            if raw_item.get("sentence_sha256") is not None or raw_item.get("short_anchor") is not None:
                raise ConfirmationError(f"{cid}: status {st!r} must not include sentence_sha256 or short_anchor")
            note = str(raw_item.get("note") or "").strip()
            if not note:
                raise ConfirmationError(f"{cid}: status {st!r} requires a non-empty note")
            entry["note"] = note
        if raw_item.get("section"):
            entry["section"] = str(raw_item["section"]).strip()
        if raw_item.get("note") and st == "confirmed":
            entry["note"] = str(raw_item["note"]).strip()
        normalized_items.append(entry)

    if include_planted_rejection:
        plant = confirmation_planted_check(paper_id, reviewer_id, claims_doc["claims"])
        if plant is not None and plant["claim_id"] not in seen_ids:
            normalized_items.append(
                {
                    "claim_id": plant["claim_id"],
                    "status": "rejected_not_asserted",
                    "note": "Planted decoy claim is not asserted in the paper.",
                }
            )

    doc: dict[str, Any] = {
        "schema_version": CONFIRMATION_SCHEMA_VERSION,
        "paper_id": paper_id,
        "claims_sha256": hashlib.sha256(claims_raw).hexdigest(),
        "claims_content_sha256": claims_content_sha256(claims_raw),
        "provenance": {
            "reviewer": reviewer,
            "reviewer_id": reviewer_id,
            "model": model,
            "confirmed_at": confirmed_at or datetime.date.today().isoformat(),
        },
        "confirmations": normalized_items,
    }
    schema_errs = _validate_schema(doc)
    if schema_errs:
        raise ConfirmationError("; ".join(schema_errs))
    return doc


def write_confirmation_record(
    paper_dir: Path,
    doc: dict[str, Any],
    *,
    contributor_id: int | None = None,
    require_task_coverage: bool = False,
    overwrite: bool = False,
) -> Path:
    """Atomically write `<paper_dir>/confirmations/<lowercase_login>.yaml` after validation."""
    pdir = Path(paper_dir)
    prov = doc.get("provenance") or {}
    reviewer = prov.get("reviewer")
    reviewer_id = prov.get("reviewer_id")
    ensure_not_self_confirmation(pdir, reviewer, reviewer_id, contributor_id=contributor_id)

    cdir = pdir / CONFIRMATIONS_DIRNAME
    if cdir.is_symlink():
        raise ConfirmationError(f"{cdir}: confirmations directory must not be a symbolic link")
    cdir.mkdir(exist_ok=True)
    dest = cdir / f"{reviewer.lower()}.yaml"
    if dest.is_symlink():
        raise ConfirmationError(f"{dest}: confirmation file must not be a symbolic link")
    if dest.exists() and not overwrite:
        raise ConfirmationError(f"{dest}: already exists (pass overwrite=True to replace)")

    encoded = yaml.safe_dump(doc, sort_keys=False)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{reviewer.lower()}.", suffix=".tmp", dir=cdir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
        problems = check_confirmation(
            pdir,
            tmp_path,
            contributor_id=contributor_id,
            require_task_coverage=False,
        )
        filtered = [
            p for p in problems
            if not p.startswith("file name ")
            and not p.startswith("confirmation file must be in ")
            and not (overwrite and f"already confirmed in {dest.name}" in p)
        ]
        if filtered:
            raise ConfirmationError("; ".join(filtered))
        os.replace(tmp_path, dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    post_problems = check_confirmation(
        pdir,
        dest,
        contributor_id=contributor_id,
        require_task_coverage=require_task_coverage,
    )
    if post_problems:
        if not overwrite:
            dest.unlink(missing_ok=True)
        raise ConfirmationError("; ".join(post_problems))
    return dest
