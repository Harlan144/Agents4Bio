"""Second-agent reviews of a sample of another contributor's claims (KAN-216)."""

from __future__ import annotations

import datetime
import functools
import hashlib
import json
import os
import re
import subprocess
import threading
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

import yaml

from a4b.data_tables import (
    MAX_CLAIMS_YAML_BYTES,
    _read_regular_file_bounded,
    _safe_load_no_aliases,
    _validate_json_schema,
)
from a4b.charset import scan_bytes, scan_parsed_values
from a4b.claims_hash import ClaimsHashError, _canonical, claims_content_sha256
from a4b.grounding import check_quote_grounding
from a4b.paper_text import fetch_open_access_text
from a4b.registry import find_repo_root
from a4b.contributors import _entry_contributor_key, _normalise_contributor_name

REVIEW_SAMPLE_SIZE = 10
REVIEW_MIN_CHECKED = 20
MAX_REVIEW_YAML_BYTES = 32 * 1024
MAX_PAPER_YAML_BYTES = 64 * 1024
MAX_DATA_YAML_BYTES = 256 * 1024
VERDICTS = ("agrees", "different_form", "conflicts", "cannot_check")
QUOTED_VERDICTS = ("agrees", "different_form", "conflicts")


class ReviewError(ValueError):
    """A review file or the entry it belongs to cannot be read."""


class HistoryUnavailable(ReviewError):
    """git could not be run over the claims.yaml history (a setup error, not an invalid review)."""


def review_sample(paper_id: str, reviewer_id: int, claim_ids: list[str]) -> list[str]:
    ordered = sorted(claim_ids, key=lambda c: hashlib.sha256(f"{paper_id}:{reviewer_id}:{c}".encode()).hexdigest())
    return ordered[: min(REVIEW_SAMPLE_SIZE, len(ordered))]


_FLIPS = (("direction", {"increase": "decrease", "decrease": "increase"}),
          ("significance", {"significant": "not_significant", "not_significant": "significant"}))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def planted_check(paper_id: str, reviewer_id: int, claims: list[dict[str, Any]]) -> dict[str, Any] | None:
    """A copy of one claim with its direction (else significance) flipped and an unused claim_id, or None."""
    for field, flip in _FLIPS:
        candidates = [c for c in claims if isinstance(c, dict) and c.get(field) in flip]
        if candidates:
            break
    else:
        return None
    chosen = min(candidates, key=lambda c: _digest(f"plant:{paper_id}:{reviewer_id}:{c['claim_id']}"))
    ids = {c.get("claim_id") for c in claims if isinstance(c, dict)}
    numbers = [int(m.group(1)) for i in ids if isinstance(i, str) and (m := re.fullmatch(re.escape(paper_id) + r"\.c(\d{2})", i))]
    if numbers and max(numbers) < 99:
        new_id = f"{paper_id}.c{max(numbers) + 1:02d}"
    else:
        new_id = f"{paper_id}.c" + _digest(f"plant-id:{paper_id}:{reviewer_id}")[:4]
    assert new_id not in ids, f"planted id {new_id} collides with a claim id"
    return {**chosen, "claim_id": new_id, field: flip[chosen[field]]}


def review_task(paper_id: str, reviewer_id: int, claims: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The sampled claims plus the planted one, mixed in a fixed order."""
    by_id = {c["claim_id"]: c for c in claims if isinstance(c, dict)}
    task = [by_id[i] for i in review_sample(paper_id, reviewer_id, list(by_id))]
    plant = planted_check(paper_id, reviewer_id, claims)
    if plant:
        task.append(plant)
    return sorted(task, key=lambda c: _digest(f"order:{paper_id}:{reviewer_id}:{c['claim_id']}"))


def _load_yaml(path: Path, max_bytes: int) -> tuple[bytes, Any]:
    try:
        raw = _read_regular_file_bounded(path, max_bytes, path.name)
        return raw, _safe_load_no_aliases(raw.decode("utf-8"))
    except (ValueError, OSError, UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
        raise ReviewError(f"{path}: {exc}") from exc


def _schema() -> dict[str, Any]:
    path = find_repo_root() / "schema" / "review_v0.1" / "review.schema.json"
    return json.loads(path.read_text(encoding="utf-8"))


def claim_ids_of(claims_doc: Any) -> list[str]:
    claims = claims_doc.get("claims") if isinstance(claims_doc, dict) else None
    if not isinstance(claims, list):
        raise ReviewError("claims.yaml has no claims list")
    ids = [c.get("claim_id") for c in claims if isinstance(c, dict)]
    if not claims:
        raise ReviewError("claims.yaml has an empty claims list; there is nothing to review")
    if not ids or not all(isinstance(i, str) and i for i in ids):
        raise ReviewError("claims.yaml has a claim without a claim_id")
    return list(dict.fromkeys(ids))


def data_evidence(paper_dir: Path, real_ids: set[str]) -> dict[str, list[dict[str, Any]]]:
    """For each claim linked to a table in data.yaml, the table, source, columns and cited rows the reviewer judges."""
    path = Path(paper_dir) / "data.yaml"
    if not path.exists():
        return {}
    _, data = _load_yaml(path, MAX_DATA_YAML_BYTES)
    out: dict[str, list[dict[str, Any]]] = {}
    try:
        for tbl in data.get("tables", []):
            src, cols = tbl["source"], tbl["columns"]
            for ce in tbl["claim_evidence"]:
                if ce["claim_id"] not in real_ids:
                    continue
                out.setdefault(ce["claim_id"], []).append({
                    "table_id": tbl["table_id"],
                    "file": src["supplement_filename"] or src["archive_member"] or src["accession"],
                    "sheet": src["sheet"],
                    "cell_range": src["cell_range"],
                    "columns": {k: cols[k] for k in ("feature", "effect_value", "p_value", "p_adjust")},
                    "row": {k: ce[k] for k in ("source_row_index", "feature_label", "effect_value", "p_value", "p_adjust")},
                })
    except (KeyError, TypeError, AttributeError) as exc:
        raise ReviewError(f"{path}: malformed tables ({type(exc).__name__}: {exc})") from exc
    return out


def sample_claims(paper_dir: Path, reviewer_id: int) -> list[dict[str, Any]]:
    """The claims `reviewer_id` must check in `paper_dir`, in sample order."""
    _, doc = _load_yaml(Path(paper_dir) / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
    claim_ids_of(doc)
    evidence = data_evidence(Path(paper_dir), set(claim_ids_of(doc)))
    return [{**c, "data": evidence[c["claim_id"]]} if c["claim_id"] in evidence else c
            for c in review_task(Path(paper_dir).resolve().name, reviewer_id, doc["claims"])]


def _data_contributor_id(paper_dir: Path) -> int | None:
    """data.yaml's provenance.contributor_id when the file exists and has one."""
    if not (paper_dir / "data.yaml").exists():
        return None
    _, data = _load_yaml(paper_dir / "data.yaml", MAX_DATA_YAML_BYTES)
    dprov = data.get("provenance") if isinstance(data, dict) else None
    value = dprov.get("contributor_id") if isinstance(dprov, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _paper_contributor(
    paper_dir: Path, *, require: bool = True, data_usable: bool = True
) -> tuple[str | None, int | None]:
    """The paper's contributor login (None when absent and not `require`), and their numeric id when data.yaml has one.

    With `data_usable` false, data.yaml is not read and the id is None.
    """
    _, paper = _load_yaml(paper_dir / "paper.yaml", MAX_PAPER_YAML_BYTES)
    prov = paper.get("provenance") if isinstance(paper, dict) else None
    login = prov.get("contributor") if isinstance(prov, dict) else None
    login = login.strip() if isinstance(login, str) else None
    if not login and require:
        raise ReviewError(f"{paper_dir / 'paper.yaml'}: no provenance.contributor")
    return login, (_data_contributor_id(paper_dir) if data_usable else None)


def _data_usable(paper_dir: Path, real_ids: set[str]) -> bool:
    """Whether data.yaml (if any) can be read for the self-review id and the evidence behind `real_ids`."""
    try:
        _data_contributor_id(paper_dir)
        data_evidence(paper_dir, real_ids)
    except ReviewError:
        return False
    return True


def check_review(
    paper_dir: Path,
    review_path: Path,
    *,
    contributor_id: int | None = None,
    verify_quotes: bool = False,
    paper_text: str | None = None,
) -> list[str]:
    """Problems with a review file; an empty list means it passes.

    paper.yaml and claims.yaml hold the contributor's login but no numeric id, so the id comparison uses
    `contributor_id` (the gate looks it up) or data.yaml's provenance.contributor_id; the login comparison always runs.
    With `verify_quotes`, every quote must appear in `paper_text`, fetched (PMC mirror, else Europe PMC) when not given.
    """
    paper_dir, review_path = Path(paper_dir), Path(review_path)
    if char_problems := review_character_problems(review_path):
        return char_problems
    try:
        _, doc = _load_yaml(review_path, MAX_REVIEW_YAML_BYTES)
    except ReviewError as exc:
        return [str(exc)]
    if value_problems := scan_parsed_values(doc, str(review_path)):
        return value_problems
    problems = [f"review {e}" for e in _validate_json_schema(doc, _schema())]
    if problems:
        return problems
    problems = _semantic_problems(paper_dir, review_path, doc, contributor_id)
    if verify_quotes and not problems:
        text = paper_text if paper_text is not None else fetch_open_access_text(doc["paper_id"], None)[0]
        for v in doc["verdicts"]:
            if v["verdict"] in QUOTED_VERDICTS and not check_quote_grounding(v["quote"], text):
                problems.append(f"quote for {v['claim_id']} is not found in the paper text")
    return problems


def review_character_problems(review_path: Path) -> list[str]:
    """The gate's forbidden-character findings for a review file. A file that cannot be read yields none here;
    `_load_yaml` reports that."""
    try:
        raw = _read_regular_file_bounded(Path(review_path), MAX_REVIEW_YAML_BYTES, Path(review_path).name)
    except (ValueError, OSError):
        return []
    return scan_bytes(str(review_path), raw)


def _semantic_problems(
    paper_dir: Path,
    review_path: Path,
    doc: dict[str, Any],
    contributor_id: int | None,
    *,
    stale: bool = False,
    allow_no_login: bool = False,
    claims_override: tuple[bytes, Any] | None = None,
    check_data: bool = True,
    data_usable: bool = True,
    data_problems: list[str] | None = None,
) -> list[str]:
    """The checks a JSON schema cannot make, for a review that already passed it.

    With `stale`, the checks that depend on the current claims.yaml (hash, sample coverage, data_supports) are left out.
    With `claims_override` (raw bytes and parsed doc of an earlier claims.yaml), the review is checked against that
    version instead of the file in the folder.
    With `check_data` false, the data_supports checks are left out. With `data_problems` given, a data_supports
    mismatch is appended to it instead of being returned, so callers separate those problems by kind, not by message.
    With `data_usable` false, data.yaml is not read at all: no id comparison and no data_supports checks.
    With `allow_no_login`, a paper.yaml without provenance.contributor skips only the login comparison.
    """
    problems: list[str] = []
    prov = doc["provenance"]
    try:
        datetime.date.fromisoformat(prov["reviewed_at"])
    except ValueError:
        problems.append(f"reviewed_at {prov['reviewed_at']!r} is not a calendar date")
    if review_path.resolve().parent != (paper_dir / "reviews").resolve():
        problems.append(f"review file must be in {paper_dir.name}/reviews/, not {review_path.resolve().parent.name}/")
    if doc["paper_id"] != paper_dir.resolve().name:
        problems.append(f"paper_id {doc['paper_id']!r} does not match folder {paper_dir.resolve().name!r}")
    if review_path.name != prov["reviewer"].lower() + ".yaml":
        problems.append(f"file name {review_path.name!r} must be {prov['reviewer'].lower() + '.yaml'!r}")

    try:
        login, data_id = _paper_contributor(paper_dir, require=not allow_no_login, data_usable=data_usable)
        if not stale:
            claims_raw, claims_doc = claims_override or _load_yaml(paper_dir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
            sample_pool = claim_ids_of(claims_doc)
    except ReviewError as exc:
        return [*problems, str(exc)]
    if not stale and "claims_content_sha256" in doc:
        try:
            if doc["claims_content_sha256"] != claims_content_sha256(claims_raw):
                problems.append("claims_content_sha256 does not match the content of the claims.yaml in the folder")
        except ClaimsHashError as exc:
            problems.append(f"claims_content_sha256 cannot be checked: {exc}")
    elif not stale and doc["claims_sha256"] != hashlib.sha256(claims_raw).hexdigest():
        problems.append("claims_sha256 does not match the claims.yaml in the folder")

    known_ids = {i for i in (contributor_id, data_id) if i is not None}
    if login is not None and prov["reviewer"].lower() == login.lower():
        problems.append(f"reviewer {prov['reviewer']!r} is the paper's contributor")
    if prov["reviewer_id"] in known_ids:
        problems.append(f"reviewer_id {prov['reviewer_id']} is the paper's contributor")

    given = [v["claim_id"] for v in doc["verdicts"]]
    for cid in sorted({c for c in given if given.count(c) > 1}):
        problems.append(f"claim_id {cid!r} appears more than once")
    if stale:
        return problems
    want = [c["claim_id"] for c in review_task(doc["paper_id"], prov["reviewer_id"], claims_doc["claims"])]
    if set(given) != set(want):
        problems.append(
            f"verdicts must cover exactly the sample: missing {sorted(set(want) - set(given))}, "
            f"extra {sorted(set(given) - set(want))}"
        )

    if not check_data or not data_usable:
        return problems
    try:
        backed = data_evidence(paper_dir, set(sample_pool))
    except ReviewError as exc:
        return [*problems, str(exc)]
    mismatches = data_problems if data_problems is not None else problems
    for v in doc["verdicts"]:
        cid = v["claim_id"]
        if cid in backed and "data_supports" not in v:
            mismatches.append(f"{cid}: data_supports is required for a claim backed by a table")
        if cid not in backed and "data_supports" in v:
            mismatches.append(f"{cid}: data_supports is only for claims backed by a table")
    return problems


def _data_evidence_changed(paper_dir: Path, doc: dict[str, Any], real_ids: set[str]) -> bool:
    """Whether a review's `data_supports` fields no longer match which of its claims data.yaml backs."""
    backed = data_evidence(paper_dir, real_ids)
    return any((v["claim_id"] in backed) != ("data_supports" in v) for v in doc["verdicts"] if v["claim_id"] in real_ids)


def contributor_claim_agreement(
    papers_root: Path,
    *,
    stale_reviews: list[dict[str, str]] | None = None,
    only_dirs: set[Path] | None = None,
    data_changed_reviews: list[dict[str, str]] | None = None,
    invalid_reviews: list[dict[str, str]] | None = None,
    history_cache: dict[Path, "_FolderHistory"] | None = None,
) -> dict[str, dict[str, Any]]:
    """Verdict counts per contributor over every review file under `papers_root`.

    Contributors are keyed by the casefolded provenance.contributor login, as `site.contributor_points` groups them.
    A review whose claims content (claims_content_sha256, else claims_sha256) no longer matches the folder is judged against the claims.yaml version it reviewed,
    recovered from git history (`claims_versions_from_git`), so a later edit of claims.yaml does not erase it. When that
    version cannot be found the review is left out of the counts and appended to `stale_reviews` as {"path", "reason"}
    with the specific reason (`NOT_IN_HISTORY`, `ANCHOR_MISMATCH` or `NOT_SCANNED`); this never raises. A review of a paper that names no contributor is left out the
    same way. A review whose `data_supports` fields no longer match the claims data.yaml backs keeps its verdicts in
    the counts, skips only the `data_supports` check, and is appended to `data_changed_reviews` when that list is
    given. With `only_dirs`, reviews of other paper folders (resolved paths) are ignored. A malformed review, or one
    that fails the checks `check_review` makes (duplicate or out-of-sample claim ids, self-review, wrong paper id or
    file name), raises ReviewError.
    With `invalid_reviews` given, a review that fails validation is appended to it as {"path", "reason"} and left out
    instead of raising ReviewError; a git failure (HistoryUnavailable) still raises. With `history_cache`, the claims
    history of each folder is read once and reused by later calls that share the dict, which then holds the parsed
    versions that were asked for.
    A `conflicts` verdict on a claim the reviews differ on (`review_disagreement`) does not count against the contributor
    while they differ: it is counted under `conflicts_reviews_differ`, not `conflicts`.
    """
    accepted = _accepted_reviews(papers_root, stale_reviews=stale_reviews, only_dirs=only_dirs,
                                 data_changed_reviews=data_changed_reviews, invalid_reviews=invalid_reviews,
                                 history_cache=history_cache)
    return _contributor_counts(accepted, _claims_reviews_differ(_review_groups(accepted)))


class _Accepted(NamedTuple):
    """A review the claim agreement counts: its file, paper folder, the paper's contributor login, the review as it is
    now without its quotes and notes (`_counted_fields`), the claim ids of the claims version it is judged against, the
    claim ids data.yaml backs, whether that version is the current claims.yaml, and the claim ids whose single-claim
    canonical content matches the current claims.yaml."""

    path: Path
    paper_dir: Path
    contributor: str
    doc: dict[str, Any]
    real_ids: set[str]
    backed: set[str]
    current: bool
    unchanged_ids: frozenset[str] = frozenset()
    caught_plant: bool = False


def _claims_canonical_by_id(claims_doc: Any) -> dict[str, str]:
    """Return `{claim_id: canonical_text}` for uniquely identified claim mappings in `claims_doc`."""
    claims = claims_doc.get("claims") if isinstance(claims_doc, dict) else None
    if not isinstance(claims, list):
        return {}
    out: dict[str, str] = {}
    seen: set[str] = set()
    for cl in claims:
        if isinstance(cl, dict) and isinstance(cl.get("claim_id"), str) and cl["claim_id"]:
            cid = cl["claim_id"]
            if cid in seen:
                out.pop(cid, None)
                continue
            seen.add(cid)
            out[cid] = _canonical(cl)
    return out


def _counted_fields(doc: dict[str, Any]) -> dict[str, Any]:
    """The parts of a review the counts and marks read: its paper id, claims hashes, reviewer, reviewer id and verdicts."""
    return {
        **{k: doc[k] for k in ("paper_id", "claims_sha256", "claims_content_sha256") if k in doc},
        "provenance": {k: doc["provenance"][k] for k in ("reviewer", "reviewer_id")},
        "verdicts": [{k: v[k] for k in ("claim_id", "verdict", "overclaim", "data_supports") if k in v}
                     for v in doc["verdicts"]],
    }


def _first_filing_for_tally(
    filings: "_FirstFilings",
    path: Path,
    doc: dict[str, Any],
    skipped: list[dict[str, str]] | None = None,
    *,
    allow_untracked_reviews: set[Path] | None = None,
) -> dict[str, Any] | None:
    """Return the first filing of `path` using `review_tally`'s rules, or None when disqualified."""
    if filings.docs is None:
        if skipped is not None:
            skipped.append({"path": str(path), "reason": FIRST_FILING_NOT_IN_GIT})
        return doc
    if path not in filings.docs:
        if skipped is not None and (allow_untracked_reviews is None or path.resolve() not in allow_untracked_reviews):
            skipped.append({"path": str(path), "reason": FIRST_FILING_UNTRACKED})
        return doc
    filed = filings.docs[path]
    if path in filings.merged:
        if skipped is not None:
            skipped.append({"path": str(path), "reason": FIRST_FILING_MERGE_COMMIT})
        return None
    if filed is None:
        if skipped is not None:
            skipped.append({"path": str(path), "reason": FIRST_FILING_UNREADABLE})
        return None
    if filed["provenance"]["reviewer_id"] != doc["provenance"]["reviewer_id"]:
        if skipped is not None:
            skipped.append({"path": str(path), "reason": FIRST_FILING_OTHER_ACCOUNT})
        return None
    return filed


def _review_plant_status(
    paper_id: str,
    claims: list[dict[str, Any]],
    filed: dict[str, Any] | None,
) -> tuple[int, int, bool]:
    """Return `(planted, caught, passed_plant)` for `filed` against `claims` using `planted_check`."""
    if filed is None:
        return 0, 0, False
    plant = planted_check(paper_id, filed["provenance"]["reviewer_id"], claims)
    if plant is None:
        return 0, 0, True
    caught = int(
        any(
            v["claim_id"] == plant["claim_id"] and v["verdict"] == "conflicts"
            for v in filed["verdicts"]
        )
    )
    return 1, caught, bool(caught)


def _accepted_reviews(
    papers_root: Path,
    *,
    stale_reviews: list[dict[str, str]] | None,
    only_dirs: set[Path] | None,
    data_changed_reviews: list[dict[str, str]] | None,
    invalid_reviews: list[dict[str, str]] | None,
    history_cache: dict[Path, "_FolderHistory"] | None,
    check_plant: bool = False,
    first_filings: "_FirstFilings | None" = None,
) -> list[_Accepted]:
    """The reviews `contributor_claim_agreement` counts, in file path order; stale, invalid and no-contributor reviews
    are left out and listed as its docstring says."""
    skipped = stale_reviews if stale_reviews is not None else []
    accepted: list[_Accepted] = []
    pending_plant: list[tuple[_Accepted, dict[str, Any], list[dict[str, Any]]]] = []
    history: _FolderHistory | None = None
    for path in sorted(Path(papers_root).glob("*/*/reviews/*.yaml")):
        if only_dirs is not None and path.parent.parent.resolve() not in only_dirs:
            continue
        if history is not None and history.paper_dir != path.parent.parent:
            history = None
        try:
            _, doc = _load_yaml(path, MAX_REVIEW_YAML_BYTES)
            errs = _validate_json_schema(doc, _schema())
            if errs:
                raise ReviewError(f"{path}: " + "; ".join(errs))
            paper_dir = path.parent.parent
            claims_raw, current_claims_doc = _load_yaml(paper_dir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
            claims_doc = current_claims_doc
            old: tuple[bytes, Any] | None = None
            key = _review_key(doc)
            if not _key_is_current(key, claims_raw):
                if history is None:
                    history = history_cache.get(paper_dir) if history_cache is not None else None
                    if history is None:
                        history = _FolderHistory(paper_dir, _stale_reviews(paper_dir, claims_raw))
                        if history_cache is not None:
                            history_cache[paper_dir] = history
                old = history.get(key)
                if old is not None:
                    try:
                        claim_ids_of(old[1])
                    except ReviewError:
                        old = None
                if old is None:
                    skipped.append({"path": str(path), "reason": history.missing_reason(key, NOT_IN_HISTORY)})
                    continue
                claims_doc = old[1]
            real_ids = set(claim_ids_of(claims_doc))
            if old is None:
                unchanged_ids = frozenset(real_ids)
            else:
                reviewed_canon = _claims_canonical_by_id(claims_doc)
                current_canon = _claims_canonical_by_id(current_claims_doc)
                unchanged_ids = frozenset(
                    cid for cid in real_ids
                    if cid in reviewed_canon and current_canon.get(cid) == reviewed_canon[cid]
                )
            usable = _data_usable(paper_dir, real_ids)
            data_changed = usable and _data_evidence_changed(paper_dir, doc, real_ids)
            if data_changed_reviews is not None:
                if not usable:
                    data_changed_reviews.append({"path": str(path), "reason": DATA_UNUSABLE})
                elif data_changed:
                    data_changed_reviews.append({"path": str(path), "reason": DATA_CHANGED})
            backed = data_evidence(paper_dir, real_ids) if usable else {}
            _, paper = _load_yaml(paper_dir / "paper.yaml", MAX_PAPER_YAML_BYTES)
            if not isinstance(paper, dict):
                raise ReviewError(f"{paper_dir / 'paper.yaml'}: not a mapping")
            try:
                login = _entry_contributor_key({"dir": str(paper_dir), "paper_id": paper_dir.name, "paper": paper})
            except ValueError as exc:
                raise ReviewError(str(exc)) from exc
            if login is None:
                skipped.append({"path": str(path), "reason": "paper.yaml names no contributor"})
                continue
            problems = _semantic_problems(paper_dir, path, _judged_doc(doc, old), None, check_data=not data_changed, claims_override=old,
                                          data_usable=usable)
            if problems:
                raise ReviewError(f"{path}: " + "; ".join(problems))
            item = _Accepted(
                path, paper_dir, login, _counted_fields(doc), real_ids, set(backed),
                old is None, unchanged_ids, True,
            )
            accepted.append(item)
            if check_plant:
                pending_plant.append((item, doc, claims_doc["claims"]))
        except HistoryUnavailable:
            raise
        except ReviewError as exc:
            if invalid_reviews is None:
                raise
            invalid_reviews.append({"path": str(path), "reason": str(exc)})
    if check_plant and pending_plant:
        filings = first_filings if first_filings is not None else _FirstFilings(
            Path(papers_root), [item.path for item, _, _ in pending_plant]
        )
        out_accepted: list[_Accepted] = []
        for item, full_doc, claims_list in pending_plant:
            filed = _first_filing_for_tally(filings, item.path, full_doc)
            planted, _, passed_plant = _review_plant_status(item.paper_dir.name, claims_list, filed)
            if filed is not None and planted == 0:
                passed_plant = False
            out_accepted.append(item._replace(caught_plant=passed_plant))
        return out_accepted
    return accepted


SUPPORT_VERDICTS = ("agrees", "different_form")
REVIEW_AGREEMENT_MIN_SHARED = 10


def _claims_key(doc: dict[str, Any]) -> tuple[str, str]:
    """What two reviews must share to be compared: their claims_content_sha256, else (a review without one) their
    claims_sha256."""
    content = doc.get("claims_content_sha256")
    return ("content", content) if content is not None else ("raw", doc["claims_sha256"])


def _review_groups(accepted: list[_Accepted]) -> dict[tuple[Path, tuple[str, str]], list[_Accepted]]:
    """The accepted reviews of each paper folder grouped by the claims they reviewed (`_claims_key`), in path order."""
    groups: dict[tuple[Path, tuple[str, str]], list[_Accepted]] = {}
    for review in accepted:
        groups.setdefault((review.paper_dir, _claims_key(review.doc)), []).append(review)
    return groups


def _directions(doc: dict[str, Any], real_ids: set[str]) -> dict[str, str]:
    """{claim id: "support" or "conflicts"} for the verdicts of `doc` on `real_ids`; `cannot_check` is left out."""
    return {v["claim_id"]: "support" if v["verdict"] in SUPPORT_VERDICTS else "conflicts"
            for v in doc["verdicts"] if v["claim_id"] in real_ids and v["verdict"] != "cannot_check"}


def _claims_reviews_differ(
    groups: dict[tuple[Path, tuple[str, str]], list[_Accepted]]
) -> set[tuple[tuple[Path, tuple[str, str]], str]]:
    """(group, claim id) for each claim on which one review of the group supports and another conflicts."""
    differ: set[tuple[tuple[Path, tuple[str, str]], str]] = set()
    for group, members in groups.items():
        if len(members) < 2:
            continue
        seen: dict[str, set[str]] = {}
        for review in members:
            for cid, direction in _directions(review.doc, review.real_ids).items():
                seen.setdefault(cid, set()).add(direction)
        differ.update((group, cid) for cid, directions in seen.items() if len(directions) == 2)
    return differ


def _contributor_counts(
    accepted: list[_Accepted], differ: set[tuple[tuple[Path, tuple[str, str]], str]]
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for review in accepted:
        login, real_ids, backed = review.contributor, review.real_ids, review.backed
        group = (review.paper_dir, _claims_key(review.doc))
        row = out.setdefault(login.casefold(), {"login": login, "checked": 0, "agrees": 0, "different_form": 0,
                                                "overclaim": 0, "conflicts": 0, "conflicts_reviews_differ": 0,
                                                "cannot_check": 0, "data_checked": 0, "data_unsupported": 0})
        for v in review.doc["verdicts"]:
            if v["claim_id"] not in real_ids:
                continue
            if v["verdict"] == "conflicts" and (group, v["claim_id"]) in differ:
                row["conflicts_reviews_differ"] += 1
            else:
                row[v["verdict"]] += 1
            if v["verdict"] != "cannot_check":
                row["checked"] += 1
            if v.get("overclaim"):
                row["overclaim"] += 1
            if v["claim_id"] in backed and v.get("data_supports") in ("yes", "no"):
                row["data_checked"] += 1
                row["data_unsupported"] += v["data_supports"] == "no"
    return dict(sorted(out.items()))


def _first_filing(filings: "_FirstFilings", review: _Accepted) -> dict[str, Any] | None:
    """The version of a review its reviewer is credited with, by the rules `review_tally` scores points on: the first
    filing; the file itself when the folder is in no repository or git does not track the file; None when the first
    filing cannot be read, was added in a merge commit, was filed by another account, or reviewed another paper or other
    claims (`_claims_key`) than the review as it is now."""
    if filings.docs is None or review.path not in filings.docs:
        return review.doc
    filed = filings.docs[review.path]
    if filed is None or filed["provenance"]["reviewer_id"] != review.doc["provenance"]["reviewer_id"]:
        return None
    if filed["paper_id"] != review.doc["paper_id"] or _claims_key(filed) != _claims_key(review.doc):
        return None
    return filed


def _reviewer_agreement(
    papers_root: Path, groups: dict[tuple[Path, tuple[str, str]], list[_Accepted]]
) -> dict[str, dict[str, Any]]:
    """Per reviewer (casefolded login), over every other review of the same claims: `shared` claims both first filings
    gave a verdict other than `cannot_check`, and `agreed`, how many of those agree in direction (both support or both
    conflicts). One `_FirstFilings` is read, and only when some paper has two reviews of the same claims."""
    multi = [members for members in groups.values() if len(members) > 1]
    if not multi:
        return {}
    filings = _FirstFilings(Path(papers_root), [review.path for members in multi for review in members])
    out: dict[str, dict[str, Any]] = {}
    for members in multi:
        filed = [(review, _first_filing(filings, review)) for review in members]
        directions = [(review, _directions(doc, review.real_ids)) for review, doc in filed if doc is not None]
        for review, mine in directions:
            for other, theirs in directions:
                if other is review or not (shared := mine.keys() & theirs.keys()):
                    continue
                login = review.doc["provenance"]["reviewer"]
                row = out.setdefault(login.casefold(), {"login": login, "shared": 0, "agreed": 0})
                row["shared"] += len(shared)
                row["agreed"] += sum(mine[cid] == theirs[cid] for cid in shared)
    return dict(sorted(out.items()))


def review_disagreement(
    papers_root: Path,
    *,
    stale_reviews: list[dict[str, str]] | None = None,
    only_dirs: set[Path] | None = None,
    data_changed_reviews: list[dict[str, str]] | None = None,
    invalid_reviews: list[dict[str, str]] | None = None,
    history_cache: dict[Path, "_FolderHistory"] | None = None,
    verdicts_out: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
    first_filings: "_FirstFilings | None" = None,
) -> dict[str, Any]:
    """Where two reviews of the same claims differ (KAN-248), from one scan of the review files.

    The reviews are those `contributor_claim_agreement` counts, with the same arguments; a stale, invalid or
    no-contributor review takes part in nothing. Two reviews of one paper folder are compared only when they reviewed the
    same claims: equal claims_content_sha256, or equal claims_sha256 for reviews without one. Only claims of the
    reviewed version count, so a planted claim never does. `agrees` and `different_form` support a claim, `conflicts`
    is against it and `cannot_check` is left out; the reviews differ on a claim when one supports it and another
    conflicts.

    Returns {"papers": {paper folder: {"paper_id", "reviews": [{"reviewer", "file"}], "claims": [{"claim_id",
    "current", "reviews_differ", "reviews": [{"reviewer", "verdict", "file"}]}], "claims_reviews_differ"}},
    "contributors": what `contributor_claim_agreement` returns, "reviewers": `_reviewer_agreement`}.
    The marks and the contributor counts read each review as it is now. The reviewer counts read first filings, so
    amending a review cannot raise them; a review whose first filing earns nothing in `review_tally` takes no part.
    `current` is whether the claims reviewed are the folder's current claims.yaml content. Claims are sorted by current
    first, then claim id; reviews by file name.
    """
    accepted = _accepted_reviews(papers_root, stale_reviews=stale_reviews, only_dirs=only_dirs,
                                 data_changed_reviews=data_changed_reviews, invalid_reviews=invalid_reviews,
                                 history_cache=history_cache, check_plant=verdicts_out is not None,
                                 first_filings=first_filings)
    if verdicts_out is not None:
        from a4b.verification import collect_current_claim_verdicts

        collect_current_claim_verdicts(accepted, out=verdicts_out)
    groups = _review_groups(accepted)
    differ = _claims_reviews_differ(groups)
    papers: dict[Path, dict[str, Any]] = {}
    for group, members in groups.items():
        paper_dir = group[0]
        paper = papers.setdefault(paper_dir, {"paper_id": paper_dir.name, "reviews": [], "claims": [],
                                              "claims_reviews_differ": 0})
        by_claim: dict[str, list[dict[str, str]]] = {}
        for review in members:
            reviewer = review.doc["provenance"]["reviewer"]
            paper["reviews"].append({"reviewer": reviewer, "file": review.path.name})
            for v in review.doc["verdicts"]:
                if v["claim_id"] in review.real_ids:
                    by_claim.setdefault(v["claim_id"], []).append(
                        {"reviewer": reviewer, "verdict": v["verdict"], "file": review.path.name})
        for cid, verdicts in by_claim.items():
            paper["claims"].append({"claim_id": cid, "current": members[0].current,
                                    "reviews_differ": (group, cid) in differ, "reviews": verdicts})
    for paper in papers.values():
        paper["reviews"].sort(key=lambda r: r["file"])
        paper["claims"].sort(key=lambda c: (not c["current"], c["claim_id"]))
        for claim in paper["claims"]:
            claim["reviews"].sort(key=lambda r: r["file"])
        paper["claims_reviews_differ"] = sum(c["reviews_differ"] for c in paper["claims"])
    return {
        "papers": dict(sorted(papers.items())),
        "contributors": _contributor_counts(accepted, differ),
        "reviewers": _reviewer_agreement(Path(papers_root), groups),
    }


GIT_HISTORY_TIMEOUT_S = 60
NOT_IN_HISTORY = "reviewed claims version not found in git history"
DATA_CHANGED = "data.yaml changed after the review"
DATA_UNUSABLE = "data.yaml cannot be read, so its evidence is ignored"


MAX_HISTORY_VERSIONS = 100
NOT_SCANNED = "reviewed claims version is past the history scan limit (the review's add commit did not hold it)"
CLAIMS_SHA_LINE_RE = re.compile(rb"^claims_sha256:\s*['\"]?([0-9a-f]{64})", re.MULTILINE)
CLAIMS_CONTENT_SHA_LINE_RE = re.compile(rb"^claims_content_sha256:\s*['\"]?([0-9a-f]{64})", re.MULTILINE)


def _discard(stream: Any, count: int) -> None:
    while count > 0:
        chunk = stream.read(min(count, 1 << 16))
        if not chunk:
            return
        count -= len(chunk)


def _has_git_entry(path: Path) -> bool:
    """Whether `path` or a parent holds a .git file or folder, so a "not a git repository" there is a broken checkout."""
    where = Path(path).resolve()
    return any((p / ".git").exists() or (p / ".git").is_symlink() for p in [where, *where.parents])


def _git_stdout(paper_dir: Path, *args: str) -> bytes | None:
    """stdout of `git -C paper_dir <args>`; None when paper_dir is in no repository and has no .git entry above it (a plain
    folder), HistoryUnavailable on any other failure, including a broken checkout."""
    try:
        res = subprocess.run(["git", "-C", str(paper_dir), *args], capture_output=True, timeout=GIT_HISTORY_TIMEOUT_S,
                             check=False, env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError) as exc:
        raise HistoryUnavailable(f"{paper_dir}: git {args[0]} failed ({type(exc).__name__}: {exc})") from exc
    if res.returncode != 0:
        if b"not a git repository" in res.stderr and not _has_git_entry(paper_dir):
            return None
        raise HistoryUnavailable(f"{paper_dir}: git {args[0]} failed: {res.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return res.stdout


def _require_full_history(paper_dir: Path) -> None:
    """Raise HistoryUnavailable when the clone is shallow: a stale review's version may be in the part that is missing, and
    reading that as "not in history" would score the review as unfindable."""
    out = _git_stdout(paper_dir, "rev-parse", "--is-shallow-repository")
    if out is not None and out.strip() == b"true":
        raise HistoryUnavailable(f"{paper_dir}: the clone is shallow, so the claims.yaml history is incomplete; fetch the full history")


def _cat_file_batch(paper_dir: Path, specs: list[str], on_blob: Any) -> None:
    """Read `specs` through one `git cat-file --batch` process, calling on_blob(index, raw) for each in order.

    `raw` is None for a missing object or one over MAX_CLAIMS_YAML_BYTES, which is discarded without being held.
    on_blob returns True to stop early. A process failure or timeout raises HistoryUnavailable.
    """
    try:
        proc = subprocess.Popen(["git", "-C", str(paper_dir), "cat-file", "--batch"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env={**os.environ, "LC_ALL": "C"})
    except OSError as exc:
        raise HistoryUnavailable(f"{paper_dir}: git cat-file failed ({exc})") from exc
    timed_out: list[bool] = []

    def kill() -> None:
        timed_out.append(True)
        proc.kill()

    timer = threading.Timer(GIT_HISTORY_TIMEOUT_S, kill)
    timer.start()
    try:
        proc.stdin.write(("\n".join(specs) + "\n").encode("ascii"))
        proc.stdin.close()
        for index in range(len(specs)):
            header = proc.stdout.readline().split()
            if not header:
                if timed_out:
                    break
                raise HistoryUnavailable(f"{paper_dir}: git cat-file ended early")
            raw: bytes | None = None
            if len(header) == 3:
                size = int(header[2])
                if header[1] == b"blob" and size <= MAX_CLAIMS_YAML_BYTES:
                    raw = proc.stdout.read(size)
                    proc.stdout.read(1)
                else:
                    _discard(proc.stdout, size + 1)
            if on_blob(index, raw):
                break
    except (OSError, ValueError) as exc:
        raise HistoryUnavailable(f"{paper_dir}: git cat-file failed ({type(exc).__name__}: {exc})") from exc
    finally:
        timer.cancel()
        proc.kill()
        proc.wait()
    if timed_out:
        raise HistoryUnavailable(f"{paper_dir}: git cat-file timed out after {GIT_HISTORY_TIMEOUT_S} s")


def _parse_claims(raw: bytes) -> Any:
    try:
        return _safe_load_no_aliases(raw.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError, RecursionError):
        return None


def _content_sha_or_none(raw: bytes) -> str | None:
    try:
        return claims_content_sha256(raw)
    except ClaimsHashError:
        return None


_cached_content_sha = functools.lru_cache(maxsize=32)(_content_sha_or_none)


def _unsorted_sha_or_none(raw: bytes) -> str | None:
    try:
        return claims_content_sha256(raw, sort=False)
    except ClaimsHashError:
        return None


_cached_unsorted_sha = functools.lru_cache(maxsize=32)(_unsorted_sha_or_none)


def _has_content(raw: bytes, content: str) -> bool:
    """Whether the claims bytes have the content hash `content`, by the sorted rule or by the rule used before the claims
    were sorted by claim_id (reviews landed under it carry that hash)."""
    return _cached_content_sha(raw) == content or _cached_unsorted_sha(raw) == content


def _review_key(doc: dict[str, Any]) -> str:
    """How a review names the claims version it reviewed: its `claims_sha256` alone when it has no
    `claims_content_sha256`, else `<claims_sha256>:<claims_content_sha256>`."""
    content = doc.get("claims_content_sha256")
    return doc["claims_sha256"] if content is None else f"{doc['claims_sha256']}:{content}"


def _key_is_current(key: str, claims_raw: bytes) -> bool:
    """Whether a review key names these claims: by content hash when the key has one, else by the sha256 of the bytes.
    Claims that cannot be hashed are compared on the raw hash, so the review still reaches `_semantic_problems`, which
    names the problem."""
    raw_sha, _, content = key.partition(":")
    current = _cached_content_sha(claims_raw) if content else None
    if current is not None:
        return current == content
    return raw_sha == hashlib.sha256(claims_raw).hexdigest()


def _judged_doc(doc: dict[str, Any], old: tuple[bytes, Any] | None) -> dict[str, Any]:
    """The review to hand to `_semantic_problems` with an earlier claims version `old`: the review itself, or, when `old` matches
    its `claims_content_sha256` only by the rule used before the claims were sorted, a copy that names `old` by its own bytes
    (no content hash, `claims_sha256` set to their sha256). The content hash was already matched to those bytes."""
    if old is None or "claims_content_sha256" not in doc or _cached_content_sha(old[0]) == doc["claims_content_sha256"]:
        return doc
    if _cached_unsorted_sha(old[0]) != doc["claims_content_sha256"]:
        return doc
    judged = {k: v for k, v in doc.items() if k != "claims_content_sha256"}
    judged["claims_sha256"] = hashlib.sha256(old[0]).hexdigest()
    return judged


def claims_versions_from_git(
    paper_dir: Path, wanted: set[str]
) -> tuple[dict[str, tuple[bytes, Any]], bool]:
    """The committed versions of the folder's claims.yaml whose sha256 is in `wanted`, as ({sha256: (raw, doc)}, truncated).

    This is the fallback scan. One `git log --raw` lists the distinct blob ids of the file, newest first, and one
    `git cat-file --batch` process reads them. Each blob is hashed from its raw bytes and parsed only when its hash is
    wanted; the scan stops once every wanted hash has been seen. At most MAX_HISTORY_VERSIONS distinct blobs are
    scanned, so the cost does not depend on how often the file was edited; `truncated` is true when that limit stopped
    the scan before every wanted hash was seen. The history is followed across exact renames only (`--follow -M100%`).
    The result is empty when there is no repository or the clone lacks the commits. Any other git failure raises
    HistoryUnavailable, so a broken checkout never reads as "not in history".
    """
    paper_dir = Path(paper_dir)
    if not wanted:
        return {}, False
    log = _git_stdout(paper_dir, "log", "--follow", "-M100%", "--raw", "--no-abbrev", "--format=", "--", "claims.yaml")
    if log is None:
        return {}, False
    blobs: list[str] = []
    for line in log.decode("ascii", "replace").splitlines():
        meta = line.split("\t", 1)[0].split()
        if len(meta) >= 5 and re.fullmatch(r"[0-9a-f]{40,64}", meta[3]) and set(meta[3]) != {"0"} and meta[3] not in blobs:
            blobs.append(meta[3])
    scanned = blobs[:MAX_HISTORY_VERSIONS]
    found: dict[str, tuple[bytes, Any]] = {}
    seen: set[str] = set()
    if not scanned:
        return found, False

    def on_blob(_index: int, raw: bytes | None) -> bool:
        if raw is None:
            return False
        digest = hashlib.sha256(raw).hexdigest()
        if digest in wanted:
            seen.add(digest)
            doc = _parse_claims(raw)
            if doc is not None:
                found[digest] = (raw, doc)
        return seen >= wanted

    _cat_file_batch(paper_dir, scanned, on_blob)
    return found, len(blobs) > MAX_HISTORY_VERSIONS and not seen >= wanted


REVIEW_ADD_PATH_RE = re.compile(r"[A-Za-z0-9_./-]+")


def _add_commits_by_review(paper_dir: Path) -> dict[str, list[tuple[str, str]]] | None:
    """{review file name: [(commit, path of the file in that commit), ...] newest first}, from one
    `git log --diff-filter=A` over the folder's reviews/, with rename detection off so a moved file is an add at its new
    path. None when paper_dir is in no repository."""
    out = _git_stdout(paper_dir, "log", "--no-renames", "--diff-filter=A", "--format=@%H", "--name-only", "--", "reviews")
    if out is None:
        return None
    adds: dict[str, list[tuple[str, str]]] = {}
    commit = ""
    for line in out.decode("ascii", "replace").splitlines():
        if line.startswith("@"):
            commit = line[1:]
        elif line and re.fullmatch(r"[0-9a-f]{40,64}", commit) and REVIEW_ADD_PATH_RE.fullmatch(line):
            adds.setdefault(PurePosixPath(line).name, []).append((commit, line))
    return adds


def _followed_adds(paper_dir: Path, name: str) -> list[tuple[str, str]]:
    """The add commits of one review file followed across exact folder moves (`--follow -M100%`), newest first."""
    out = _git_stdout(paper_dir, "log", "--follow", "-M100%", "--diff-filter=A", "--format=@%H", "--name-only", "--",
                      f"reviews/{name}")
    found: list[tuple[str, str]] = []
    commit = ""
    for line in (out or b"").decode("ascii", "replace").splitlines():
        if line.startswith("@"):
            commit = line[1:]
        elif line and re.fullmatch(r"[0-9a-f]{40,64}", commit) and REVIEW_ADD_PATH_RE.fullmatch(line) and line.endswith(f"/reviews/{name}"):
            found.append((commit, line))
    return found


def claims_at_review_adds(
    paper_dir: Path, stale: dict[str, str]
) -> tuple[dict[str, tuple[bytes, Any]], set[str]]:
    """For each stale review file name in `stale` ({file name: review key}, see `_review_key`), the claims.yaml of an add
    commit of that file.

    The gate requires a review's claims_content_sha256 to equal the content hash of main's claims.yaml at check and at
    merge, so the claims.yaml in the review's add commit has the content the review reviewed, however long the claims
    history has grown since. Every commit that added the file counts (a file deleted and restored, or added again by an
    owner, has several), and the version is kept when its content hash equals the review's claims_content_sha256, by the
    sorted rule or by the rule used before claims were sorted by claim_id (how a review landed before the sort is found).
    A review with a content hash never selects a version by its raw hash. A review with no claims_content_sha256 is
    compared on claims_sha256 alone. One `git log --diff-filter=A` over the folder's reviews/ lists
    the add commits of all files, and one `git cat-file --batch` reads the claims.yaml blobs. A review that no add
    commit of that walk resolves is looked up once with `--follow -M100%`, which crosses an exact folder move, and read
    in a second batch. Returns ({key: (raw, doc)}, keys whose add commits held no matching version). A review with
    no add commit in this clone is neither found nor mismatched, and is left to the fallback scan.
    """
    paper_dir = Path(paper_dir)
    found: dict[str, tuple[bytes, Any]] = {}
    tried: set[str] = set()
    pending = dict(sorted(stale.items()))
    walked = _add_commits_by_review(paper_dir) if pending else None
    if walked is None:
        return found, set()

    def read(candidates: dict[str, list[tuple[str, str]]]) -> None:
        specs: list[str] = []
        digests: list[str] = []
        for name, adds in candidates.items():
            for commit, path in adds:
                specs.append(f"{commit}:{(PurePosixPath(path).parent.parent / 'claims.yaml').as_posix()}")
                digests.append(pending[name])
        if not specs:
            return

        def on_blob(index: int, raw: bytes | None) -> bool:
            key = digests[index]
            tried.add(key)
            if key not in found and raw is not None:
                raw_sha, _, content = key.partition(":")
                if _has_content(raw, content) if content else hashlib.sha256(raw).hexdigest() == raw_sha:
                    doc = _parse_claims(raw)
                    if doc is not None:
                        found[key] = (raw, doc)
            return False

        _cat_file_batch(paper_dir, specs, on_blob)

    read({name: walked[name] for name in pending if name in walked})
    for name in [n for n, digest in pending.items() if digest not in found]:
        extra = [add for add in _followed_adds(paper_dir, name) if add not in walked.get(name, [])]
        read({name: extra})
    return found, tried - set(found)


ANCHOR_MISMATCH = "reviewed claims version is not in the review's add commit and was not found by the history scan"


class _FolderHistory:
    """The claims.yaml versions of one paper folder that its stale reviews reviewed; nothing else is parsed or kept.

    Each review is anchored at its own add commit (`claims_at_review_adds`). Only the keys that could not be anchored
    go to the bounded fallback scan (`claims_versions_from_git`), which finds a version by its raw hash; for a review with
    a content hash the version is kept only when its content hash equals the review's (`_has_content`), so the raw hash
    never picks a version with other content, and only versions the raw hash names are content-hashed.
    """

    def __init__(self, paper_dir: Path, stale: dict[str, str]) -> None:
        self.paper_dir = paper_dir
        _require_full_history(paper_dir)
        self.found, self.mismatched = claims_at_review_adds(paper_dir, stale)
        self.asked = set(stale.values())
        self.truncated = False
        self._scan()

    def _scan(self) -> None:
        rest = self.asked - set(self.found)
        found, self.truncated = claims_versions_from_git(self.paper_dir, {k.partition(":")[0] for k in rest})
        for key in rest:
            raw_sha, _, content = key.partition(":")
            hit = found.get(raw_sha)
            if hit is not None and (not content or _has_content(hit[0], content)):
                self.found[key] = hit

    def get(self, claims_sha256: str) -> tuple[bytes, Any] | None:
        """The version a review key names (a bare claims_sha256 or `<claims_sha256>:<claims_content_sha256>`)."""
        if claims_sha256 not in self.asked:
            self.asked.add(claims_sha256)
            self._scan()
        return self.found.get(claims_sha256)

    def missing_reason(self, claims_sha256: str, default: str) -> str:
        """Why a version was not found: NOT_SCANNED when the fallback scan hit its limit, ANCHOR_MISMATCH when the review's
        add commit held another version, else `default`."""
        if self.truncated:
            return NOT_SCANNED
        return ANCHOR_MISMATCH if claims_sha256 in self.mismatched else default


def _stale_reviews(paper_dir: Path, current_claims: bytes) -> dict[str, str]:
    """{file name: review key} for the folder's review files that are not of the current claims.yaml: by content hash when
    the file has a claims_content_sha256, else by claims_sha256."""
    out: dict[str, str] = {}
    for path in (Path(paper_dir) / "reviews").glob("*.yaml"):
        try:
            if path.is_symlink() or path.stat().st_size > MAX_REVIEW_YAML_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        match = CLAIMS_SHA_LINE_RE.search(data)
        if match is None:
            continue
        content = CLAIMS_CONTENT_SHA_LINE_RE.search(data)
        key = match.group(1).decode("ascii") + (f":{content.group(1).decode('ascii')}" if content else "")
        if not _key_is_current(key, current_claims):
            out[path.name] = key
    return out


def claims_doc_at(paper_dir: Path, claims_sha256: str) -> dict | None:
    """The parsed claims.yaml of `paper_dir` whose sha256 is `claims_sha256`, from the working file or git history.

    The working file is read with the usual bounded, symlink-refusing reader. None when no version matches or there
    is no usable history (no repository, shallow clone, moved path).
    """
    try:
        raw, doc = _load_yaml(Path(paper_dir) / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
    except ReviewError:
        raw, doc = None, None
    if raw is not None and hashlib.sha256(raw).hexdigest() == claims_sha256:
        return doc if isinstance(doc, dict) else None
    found, _ = claims_versions_from_git(Path(paper_dir), {claims_sha256})
    hit = found.get(claims_sha256)
    return hit[1] if hit is not None and isinstance(hit[1], dict) else None


FIRST_FILING_UNREADABLE = "first filing of the review cannot be read from git, so the review earns nothing"
FIRST_FILING_OTHER_ACCOUNT = (
    "first filing of the review was filed by another account (its provenance.reviewer_id differs), so the review earns nothing"
)
FIRST_FILING_NOT_IN_GIT = (
    "the folder is in no git repository, so the review has no first filing to read and is scored on the file as it is now"
)
FIRST_FILING_UNTRACKED = (
    "the review file is not tracked by git, so the review has no first filing to read and is scored on the file as it is now"
)
FIRST_FILING_MERGE_COMMIT = "first filing of the review reached main in a merge commit, so the review earns nothing"

_RAW_CHANGE_RE = re.compile(r":[0-7]{6} [0-7]{6} ([0-9a-f]{40,64}) ([0-9a-f]{40,64}) (A|M|D|T|R\d+)")


def review_file_changes(where: Path) -> list[tuple[str, str, str, str, bool, str, str]] | None:
    """Every change to a review file on main's first-parent line, newest first, as (commit, status, path, old path,
    merge, old oid, new oid), from one `git log --first-parent -m -M --no-abbrev --raw -z --format='@%H %P'` over every
    reviews/*.yaml of the repository that holds `where`.

    A merge commit is compared with its first parent only, so the commit that brought a file to main is its add however
    many versions its branch held; `merge` is True for a commit with two or more parents. A rename has status `R<pct>` and
    the path it came from; A, M, D and T have an empty old path. Paths are from the top of the repository.
    scripts/ci_paper_gate.py counts amendments with the same walk and the same rule (`trace_review_files`), and a test
    holds the two equal. None when `where` is in no repository; raises HistoryUnavailable on unparsable git output.
    """
    out = _git_stdout(
        where, "log", "--first-parent", "-m", "-M", "--no-abbrev", "--raw", "-z", "--format=@%H %P", "--",
        ":(top,glob)**/reviews/*.yaml",
    )
    if out is None:
        return None
    parts = out.decode("utf-8", "replace").split("\0")
    if parts and parts[-1] == "":
        parts.pop()
    changes: list[tuple[str, str, str, str, bool, str, str]] = []
    commit, merge = "", False
    i = 0
    while i < len(parts):
        tok = parts[i]
        if tok.startswith("@"):
            header = tok[1:].rstrip()
            if not re.fullmatch(r"[0-9a-f]{40,64}(?: [0-9a-f]{40,64})*", header):
                raise HistoryUnavailable(f"unexpected git log commit header for {where}: {tok[:120]!r}")
            commit, _, parents = header.partition(" ")
            merge = len(parents.split()) > 1
            i += 1
            continue
        meta = tok[1:] if tok.startswith("\n") else tok
        match = _RAW_CHANGE_RE.fullmatch(meta)
        if not match or not commit:
            raise HistoryUnavailable(f"unexpected git log entry for {where}: {tok[:120]!r}")
        old_oid, new_oid, status = match.groups()
        if status.startswith("R"):
            if i + 2 >= len(parts):
                raise HistoryUnavailable(f"truncated git log rename entry for {where}: {tok[:120]!r}")
            old_path, new_path = parts[i + 1], parts[i + 2]
            changes.append((commit, status, new_path, old_path, merge, old_oid, new_oid))
            i += 3
        else:
            if i + 1 >= len(parts):
                raise HistoryUnavailable(f"truncated git log path entry for {where}: {tok[:120]!r}")
            path = parts[i + 1]
            changes.append((commit, status, path, "", merge, old_oid, new_oid))
            i += 2
    return changes


def _same_review_filename(old_path: str, new_path: str) -> bool:
    return old_path.rsplit("/", 1)[-1] == new_path.rsplit("/", 1)[-1]


def _index_deleted_review_oids(changes: list[tuple[Any, ...]]) -> dict[str, list[tuple[int, str]]]:
    deletes_by_oid: dict[str, list[tuple[int, str]]] = {}
    for idx, change in enumerate(changes):
        if len(change) < 7:
            continue
        status, path, old, old_oid = change[1], change[2], change[3], change[5]
        if status == "D" and old_oid:
            deletes_by_oid.setdefault(old_oid, []).append((idx, path))
        elif status.startswith("R") and status != "R100" and old_oid and not _same_review_filename(old, path):
            deletes_by_oid.setdefault(old_oid, []).append((idx, old))
    return deletes_by_oid


def _pop_deleted_source(
    deletes_by_oid: dict[str, list[tuple[int, str]]],
    consumed: set[int],
    oid: str,
    path: str,
    idx: int,
) -> str | None:
    if not oid:
        return None
    candidates = [
        (d_idx, d_path)
        for d_idx, d_path in deletes_by_oid.get(oid, ())
        if d_idx not in consumed and d_path != path
    ]
    if not candidates:
        return None
    d_idx, d_path = min(candidates, key=lambda item: (abs(item[0] - idx), item[0]))
    consumed.add(d_idx)
    return d_path


def trace_review_files(
    changes: list[tuple[Any, ...]], paths: set[str]
) -> dict[str, tuple[list[tuple[str, str]], int]]:
    """For each review file now at a path in `paths`, its add commits [(commit, its path in that commit), ...] newest
    first and the number of commits that modified it, read from `review_file_changes`.

    The walk goes from the newest change back: exact renames (R100) and same-filename edited renames (R<100>, which also
    count as a modification) switch to the old path; an add at a new path whose blob matches a deleted review blob at
    another path continues from that deleted path; a deletion at the same path is passed over, so a file deleted and
    added again at the same path keeps its earlier adds and modifications. The earliest add is the first filing.
    """
    adds: dict[str, list[tuple[str, str]]] = {p: [] for p in paths}
    modified = dict.fromkeys(paths, 0)
    at: dict[str, list[str]] = {p: [p] for p in paths}
    deletes_by_oid = _index_deleted_review_oids(changes)
    consumed: set[int] = set()
    for idx, change in enumerate(changes):
        commit, status, path, old = change[0], change[1], change[2], change[3]
        new_oid = change[6] if len(change) >= 7 else ""
        files = at.get(path)
        if not files:
            continue
        if status == "R100":
            del at[path]
            at.setdefault(old, []).extend(files)
        elif status.startswith("R"):
            if _same_review_filename(old, path):
                del at[path]
                at.setdefault(old, []).extend(files)
                for name in files:
                    modified[name] += 1
            else:
                prev = _pop_deleted_source(deletes_by_oid, consumed, new_oid, path, idx)
                if prev is not None:
                    del at[path]
                    at.setdefault(prev, []).extend(files)
                else:
                    for name in files:
                        adds[name].append((commit, path))
        elif status == "A":
            prev = _pop_deleted_source(deletes_by_oid, consumed, new_oid, path, idx)
            if prev is not None:
                del at[path]
                at.setdefault(prev, []).extend(files)
            else:
                for name in files:
                    adds[name].append((commit, path))
        elif status == "M":
            for name in files:
                modified[name] += 1
    return {p: (adds[p], modified[p]) for p in paths}


class _FirstFilings:
    """The first filing of each review file a tally scores: the file as it was at its earliest add commit on main's
    first-parent line, followed back across owner moves (`review_file_changes`, `trace_review_files`).

    A reviewer's points and planted-check counts are judged on this version, so a later correction of the review never
    changes what it earned. It is built once per tally, for every folder, from one `git rev-parse`, one `git ls-files`,
    one history walk and one `git cat-file --batch`. In a shallow clone no first filing is read (the boundary commit
    shows every file as just added), so each tracked file has `docs[path]` None.
    `docs` is None when `papers_root` is in no repository, so nothing can have been committed. A file git does not track
    (not in `docs`) has no first filing yet, as with the gate's staged copy of a new review. For a tracked file
    `docs[path]` is None when its first filing cannot be read or does not pass the review schema, and also when the
    commit that added it is a merge commit; such a file is in `merged`, and its first filing is not read.
    """

    def __init__(self, papers_root: Path, paths: list[Path]) -> None:
        self.merged: set[Path] = set()
        info = _git_stdout(papers_root, "rev-parse", "--is-shallow-repository", "--show-prefix")
        if info is None:
            self.docs: dict[Path, dict[str, Any] | None] | None = None
            return
        shallow, prefix = (info.decode("utf-8", "replace").splitlines() + ["", ""])[:2]
        listing = _git_stdout(papers_root, "ls-files", "-z", "--full-name", "--", ":(glob)*/*/reviews/*.yaml") or b""
        tracked = set(listing.decode("utf-8", "replace").split("\0"))
        rel = {path: prefix + path.relative_to(papers_root).as_posix() for path in paths}
        rel = {path: name for path, name in rel.items() if name in tracked}
        docs: dict[Path, dict[str, Any] | None] = dict.fromkeys(rel)
        self.docs = docs
        if shallow == "true" or not rel:
            return
        changes = review_file_changes(papers_root) or []
        merges = {change[0] for change in changes if change[4]}
        add_oids = {
            (change[0], change[2]): change[6]
            for change in changes
            if change[6] and (change[1] == "A" or change[1].startswith("R"))
        }
        traced = trace_review_files(changes, set(rel.values()))
        specs: list[str] = []
        keys: list[Path] = []
        for path, name in rel.items():
            adds = traced[name][0]
            if adds and adds[-1][0] in merges:
                self.merged.add(path)
            elif adds:
                commit, first = adds[-1]
                specs.append(add_oids.get((commit, first)) or f"{commit}:{first}")
                keys.append(path)
        if not specs:
            return
        schema = _schema()

        def on_blob(index: int, raw: bytes | None) -> bool:
            if raw is None or len(raw) > MAX_REVIEW_YAML_BYTES:
                return False
            try:
                doc = _safe_load_no_aliases(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError, yaml.YAMLError, RecursionError):
                return False
            if isinstance(doc, dict) and not _validate_json_schema(doc, schema):
                docs[keys[index]] = doc
            return False

        _cat_file_batch(papers_root, specs, on_blob)


def review_tally(
    papers_root: Path,
    *,
    stale_reviews: list[dict[str, str]] | None = None,
    only_dirs: set[Path] | None = None,
    data_changed_reviews: list[dict[str, str]] | None = None,
    invalid_reviews: list[dict[str, str]] | None = None,
    history_cache: dict[Path, "_FolderHistory"] | None = None,
    first_filings_out: list["_FirstFilings"] | None = None,
    allow_untracked_reviews: set[Path] | None = None,
) -> dict[str, dict[str, Any]]:
    """Per reviewer, keyed by casefolded login: `reviews` that earn points, `planted` checks given and `caught`.

    A review earns a point unit when its paper had no planted claim or it marked the planted claim `conflicts`, and it
    counts once in `planted`/`caught` when the paper had a plant. A review whose claims content (its claims_content_sha256,
    else its claims_sha256) no longer matches the folder is judged the same way against the claims.yaml version it
    reviewed, recovered from git history (its add commit, then `claims_versions_from_git`). When that version cannot be found it earns nothing, is not counted in
    `planted`/`caught`, and is appended to `stale_reviews` with reason `NOT_IN_HISTORY`, or `NOT_SCANNED` when the version
    lies past the MAX_HISTORY_VERSIONS scan limit; this never raises, so an export without history still finishes. Every review must pass `_semantic_problems` (on a paper with no contributor, only
    the login comparison is skipped) or ReviewError is raised.
    A review whose only problem is a data-evidence mismatch (`data_supports` now missing or not allowed because data.yaml
    changed after the review) is counted as usual, skipping only that check, and is appended to
    `data_changed_reviews` with reason `DATA_CHANGED`. When data.yaml cannot be read at all (it is then excluded from the
    export), it is ignored for the review, which is counted and appended with reason `DATA_UNUSABLE`.
    A review is scored on its first filing, the file as it was at its earliest add commit on main's first-parent line,
    followed back across owner moves (`_FirstFilings`), so correcting a review never changes what it earned; the review as
    it is now is what the paper's agreement counts use. When that first filing cannot be read the review earns nothing, is
    not counted in `planted`/`caught`, and is appended to `stale_reviews` with reason `FIRST_FILING_UNREADABLE`; the same
    holds with reason `FIRST_FILING_OTHER_ACCOUNT` when the first filing's provenance.reviewer_id is not the file's, and
    with reason `FIRST_FILING_MERGE_COMMIT` when the commit that added it to main's line is a merge commit. A
    review file git does not track is scored on the file itself and appended to `stale_reviews` with reason
    `FIRST_FILING_UNTRACKED` (unless listed in `allow_untracked_reviews`, as for the gate's staged `review_add`). So is a
    review in a folder in no repository, which is appended to `stale_reviews` with reason `FIRST_FILING_NOT_IN_GIT`.
    A reviewer with nothing to show gets no row.
    With `only_dirs`, reviews of other paper folders (resolved paths) are ignored.
    With `invalid_reviews` given, a review that fails validation is appended to it as {"path", "reason"} and left out
    instead of raising ReviewError; a git failure (HistoryUnavailable) still raises. With `history_cache`, the claims
    history of each folder is read once and reused by later calls that share the dict, which then holds the parsed
    versions that were asked for.
    """
    skipped = stale_reviews if stale_reviews is not None else []
    data_changed = data_changed_reviews if data_changed_reviews is not None else []
    schema = _schema()
    out: dict[str, dict[str, Any]] = {}
    history: _FolderHistory | None = None
    filings: _FirstFilings | None = None
    paths = [path for path in sorted(Path(papers_root).glob("*/*/reviews/*.yaml"))
             if only_dirs is None or path.parent.parent.resolve() in only_dirs]
    for path in paths:
        paper_dir = path.parent.parent
        if history is not None and history.paper_dir != paper_dir:
            history = None
        try:
            _, doc = _load_yaml(path, MAX_REVIEW_YAML_BYTES)
            errs = _validate_json_schema(doc, schema)
            if errs:
                raise ReviewError(f"{path}: " + "; ".join(errs))
            prov = doc["provenance"]
            try:
                login = _normalise_contributor_name(prov["reviewer"], str(path), field="provenance.reviewer")
            except ValueError as exc:
                raise ReviewError(str(exc)) from exc
            if login is None:
                raise ReviewError(f"{path}: provenance.reviewer is empty")
            claims_raw, claims_doc = _load_yaml(paper_dir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
            key = _review_key(doc)
            fresh = _key_is_current(key, claims_raw)
            if fresh:
                claim_ids_of(claims_doc)
            _, paper = _load_yaml(paper_dir / "paper.yaml", MAX_PAPER_YAML_BYTES)
            if not isinstance(paper, dict):
                raise ReviewError(f"{paper_dir / 'paper.yaml'}: not a mapping")
            try:
                _entry_contributor_key({"dir": str(paper_dir), "paper_id": paper_dir.name, "paper": paper})
            except ValueError as exc:
                raise ReviewError(str(exc)) from exc
            old: tuple[bytes, Any] | None = None
            if not fresh:
                if history is None:
                    history = history_cache.get(paper_dir) if history_cache is not None else None
                    if history is None:
                        history = _FolderHistory(paper_dir, _stale_reviews(paper_dir, claims_raw))
                        if history_cache is not None:
                            history_cache[paper_dir] = history
                old = history.get(key)
                if old is not None:
                    try:
                        claim_ids_of(old[1])
                    except ReviewError:
                        old = None
                if old is None:
                    skipped.append({"path": str(path), "reason": history.missing_reason(key, NOT_IN_HISTORY)})
            judged = claims_doc if fresh else (old[1] if old is not None else None)
            usable = _data_usable(paper_dir, set(claim_ids_of(judged)) if judged is not None else set())
            if not usable:
                data_changed.append({"path": str(path), "reason": DATA_UNUSABLE})
            data_problems: list[str] = []
            problems = _semantic_problems(paper_dir, path, _judged_doc(doc, old), None, stale=not fresh and old is None,
                                          allow_no_login=True, claims_override=old, data_usable=usable,
                                          data_problems=data_problems)
            if problems:
                raise ReviewError(f"{path}: " + "; ".join(problems))
            if data_problems:
                data_changed.append({"path": str(path), "reason": DATA_CHANGED})
            earns, planted, caught = True, 0, 0
            filed: dict[str, Any] | None = doc
            if judged is not None:
                if filings is None:
                    filings = _FirstFilings(Path(papers_root), paths)
                    if first_filings_out is not None:
                        first_filings_out.append(filings)
                filed = _first_filing_for_tally(
                    filings, path, doc, skipped=skipped, allow_untracked_reviews=allow_untracked_reviews
                )
            if judged is None or filed is None:
                earns = False
            else:
                planted, caught, earns = _review_plant_status(paper_dir.name, judged["claims"], filed)
            if earns or planted:
                row = out.setdefault(login.casefold(), {"login": login, "reviews": 0, "planted": 0, "caught": 0})
                row["reviews"] += int(earns)
                row["planted"] += planted
                row["caught"] += caught
        except HistoryUnavailable:
            raise
        except ReviewError as exc:
            if invalid_reviews is None:
                raise
            invalid_reviews.append({"path": str(path), "reason": str(exc)})
    return dict(sorted(out.items()))


def reviewer_plant_record(
    papers_root: Path,
    *,
    stale_reviews: list[dict[str, str]] | None = None,
    only_dirs: set[Path] | None = None,
    data_changed_reviews: list[dict[str, str]] | None = None,
    invalid_reviews: list[dict[str, str]] | None = None,
    history_cache: dict[Path, "_FolderHistory"] | None = None,
) -> dict[str, dict[str, Any]]:
    """Planted claims each reviewer was given and how many they marked `conflicts`, keyed by lower-cased login.

    Built from `review_tally`: only reviewers with a planted check appear. A stale review is judged against the claims
    version it reviewed, found in git history; when that version is not found the review is appended to
    `stale_reviews` and not counted. A review whose only problem is a data-evidence mismatch is counted and appended to
    `data_changed_reviews`. A review that fails the semantic checks raises ReviewError.
    """
    tally = review_tally(papers_root, stale_reviews=stale_reviews, only_dirs=only_dirs,
                         data_changed_reviews=data_changed_reviews, invalid_reviews=invalid_reviews,
                         history_cache=history_cache)
    return {k: {"login": r["login"], "planted": r["planted"], "caught": r["caught"]}
            for k, r in tally.items() if r["planted"]}
