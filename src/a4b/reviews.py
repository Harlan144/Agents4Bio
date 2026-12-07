"""Second-agent reviews of a sample of another contributor's claims (KAN-216)."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import subprocess
import threading
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from a4b.data_tables import (
    MAX_CLAIMS_YAML_BYTES,
    _read_regular_file_bounded,
    _safe_load_no_aliases,
    _validate_json_schema,
)
from a4b.charset import scan_bytes, scan_parsed_values
from a4b.claims_hash import ClaimsHashError, claims_content_sha256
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
    With `verify_quotes`, every quote must appear in `paper_text`, fetched from Europe PMC when not given.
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
    if not stale and doc["claims_sha256"] != hashlib.sha256(claims_raw).hexdigest():
        problems.append("claims_sha256 does not match the claims.yaml in the folder")
    if not stale and "claims_content_sha256" in doc:
        try:
            if doc["claims_content_sha256"] != claims_content_sha256(claims_raw):
                problems.append("claims_content_sha256 does not match the content of the claims.yaml in the folder")
        except ClaimsHashError as exc:
            problems.append(f"claims_content_sha256 cannot be checked: {exc}")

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
    A review whose claims_sha256 no longer matches the folder is judged against the claims.yaml version it reviewed,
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
    """
    skipped = stale_reviews if stale_reviews is not None else []
    out: dict[str, dict[str, Any]] = {}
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
            claims_raw, claims_doc = _load_yaml(paper_dir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
            old: tuple[bytes, Any] | None = None
            if doc["claims_sha256"] != hashlib.sha256(claims_raw).hexdigest():
                if history is None:
                    history = history_cache.get(paper_dir) if history_cache is not None else None
                    if history is None:
                        history = _FolderHistory(paper_dir, _stale_reviews(paper_dir, claims_raw))
                        if history_cache is not None:
                            history_cache[paper_dir] = history
                old = history.get(doc["claims_sha256"])
                if old is not None:
                    try:
                        claim_ids_of(old[1])
                    except ReviewError:
                        old = None
                if old is None:
                    skipped.append({"path": str(path), "reason": history.missing_reason(
                        doc["claims_sha256"], NOT_IN_HISTORY)})
                    continue
                claims_doc = old[1]
            real_ids = set(claim_ids_of(claims_doc))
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
            problems = _semantic_problems(paper_dir, path, doc, None, check_data=not data_changed, claims_override=old,
                                          data_usable=usable)
            if problems:
                raise ReviewError(f"{path}: " + "; ".join(problems))
            row = out.setdefault(login.casefold(), {"login": login, "checked": 0, "agrees": 0, "different_form": 0,
                                                    "overclaim": 0, "conflicts": 0, "cannot_check": 0,
                                                    "data_checked": 0, "data_unsupported": 0})
            for v in doc["verdicts"]:
                if v["claim_id"] not in real_ids:
                    continue
                row[v["verdict"]] += 1
                if v["verdict"] != "cannot_check":
                    row["checked"] += 1
                if v.get("overclaim"):
                    row["overclaim"] += 1
                if v["claim_id"] in backed and v.get("data_supports") in ("yes", "no"):
                    row["data_checked"] += 1
                    row["data_unsupported"] += v["data_supports"] == "no"
        except HistoryUnavailable:
            raise
        except ReviewError as exc:
            if invalid_reviews is None:
                raise
            invalid_reviews.append({"path": str(path), "reason": str(exc)})
    return dict(sorted(out.items()))


GIT_HISTORY_TIMEOUT_S = 60
NOT_IN_HISTORY = "reviewed claims version not found in git history"
DATA_CHANGED = "data.yaml changed after the review"
DATA_UNUSABLE = "data.yaml cannot be read, so its evidence is ignored"


MAX_HISTORY_VERSIONS = 100
NOT_SCANNED = "reviewed claims version is past the history scan limit (the review's add commit did not hold it)"
CLAIMS_SHA_LINE_RE = re.compile(rb"^claims_sha256:\s*['\"]?([0-9a-f]{64})", re.MULTILINE)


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
    """For each stale review file name in `stale` ({file name: claims_sha256}), the claims.yaml of an add commit of that file.

    The gate requires a review's claims_sha256 to equal main's claims.yaml at check and at merge, so the claims.yaml in
    the review's add commit is the version it reviewed, however long the claims history has grown since. Every commit
    that added the file counts (a file deleted and restored, or added again by an owner, has several), and the version is
    kept when its sha256 equals the review's claims_sha256. One `git log --diff-filter=A` over the folder's reviews/ lists
    the add commits of all files, and one `git cat-file --batch` reads the claims.yaml blobs. A review that no add
    commit of that walk resolves is looked up once with `--follow -M100%`, which crosses an exact folder move, and read
    in a second batch. Returns ({sha256: (raw, doc)}, hashes whose add commits held no matching version). A review with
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
            digest = digests[index]
            tried.add(digest)
            if digest not in found and raw is not None and hashlib.sha256(raw).hexdigest() == digest:
                doc = _parse_claims(raw)
                if doc is not None:
                    found[digest] = (raw, doc)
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

    Each review is anchored at its own add commit (`claims_at_review_adds`). Only the hashes that could not be anchored
    go to the bounded fallback scan (`claims_versions_from_git`).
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
        found, self.truncated = claims_versions_from_git(self.paper_dir, rest)
        self.found.update(found)

    def get(self, claims_sha256: str) -> tuple[bytes, Any] | None:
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
    """{file name: claims_sha256} for the folder's review files whose hash differs from the current claims.yaml."""
    current = hashlib.sha256(current_claims).hexdigest()
    out: dict[str, str] = {}
    for path in (Path(paper_dir) / "reviews").glob("*.yaml"):
        try:
            if path.is_symlink() or path.stat().st_size > MAX_REVIEW_YAML_BYTES:
                continue
            match = CLAIMS_SHA_LINE_RE.search(path.read_bytes())
        except OSError:
            continue
        if match and match.group(1).decode("ascii") != current:
            out[path.name] = match.group(1).decode("ascii")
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


def review_tally(
    papers_root: Path,
    *,
    stale_reviews: list[dict[str, str]] | None = None,
    only_dirs: set[Path] | None = None,
    data_changed_reviews: list[dict[str, str]] | None = None,
    invalid_reviews: list[dict[str, str]] | None = None,
    history_cache: dict[Path, "_FolderHistory"] | None = None,
) -> dict[str, dict[str, Any]]:
    """Per reviewer, keyed by casefolded login: `reviews` that earn points, `planted` checks given and `caught`.

    A review earns a point unit when its paper had no planted claim or it marked the planted claim `conflicts`, and it
    counts once in `planted`/`caught` when the paper had a plant. A review whose claims_sha256 no longer matches the
    folder is judged the same way against the claims.yaml version it reviewed, recovered from git history
    (`claims_versions_from_git`). When that version cannot be found it earns nothing, is not counted in
    `planted`/`caught`, and is appended to `stale_reviews` with reason `NOT_IN_HISTORY`, or `NOT_SCANNED` when the version
    lies past the MAX_HISTORY_VERSIONS scan limit; this never raises, so an export without history still finishes. Every review must pass `_semantic_problems` (on a paper with no contributor, only
    the login comparison is skipped) or ReviewError is raised.
    A review whose only problem is a data-evidence mismatch (`data_supports` now missing or not allowed because data.yaml
    changed after the review) is counted as usual, skipping only that check, and is appended to
    `data_changed_reviews` with reason `DATA_CHANGED`. When data.yaml cannot be read at all (it is then excluded from the
    export), it is ignored for the review, which is counted and appended with reason `DATA_UNUSABLE`.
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
    for path in sorted(Path(papers_root).glob("*/*/reviews/*.yaml")):
        paper_dir = path.parent.parent
        if only_dirs is not None and paper_dir.resolve() not in only_dirs:
            continue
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
            fresh = doc["claims_sha256"] == hashlib.sha256(claims_raw).hexdigest()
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
                old = history.get(doc["claims_sha256"])
                if old is not None:
                    try:
                        claim_ids_of(old[1])
                    except ReviewError:
                        old = None
                if old is None:
                    skipped.append({"path": str(path), "reason": history.missing_reason(doc["claims_sha256"], NOT_IN_HISTORY)})
            judged = claims_doc if fresh else (old[1] if old is not None else None)
            usable = _data_usable(paper_dir, set(claim_ids_of(judged)) if judged is not None else set())
            if not usable:
                data_changed.append({"path": str(path), "reason": DATA_UNUSABLE})
            data_problems: list[str] = []
            problems = _semantic_problems(paper_dir, path, doc, None, stale=not fresh and old is None,
                                          allow_no_login=True, claims_override=old, data_usable=usable,
                                          data_problems=data_problems)
            if problems:
                raise ReviewError(f"{path}: " + "; ".join(problems))
            if data_problems:
                data_changed.append({"path": str(path), "reason": DATA_CHANGED})
            earns, planted, caught = True, 0, 0
            if judged is None:
                earns = False
            else:
                plant = planted_check(paper_dir.name, prov["reviewer_id"], judged["claims"])
                if plant is not None:
                    planted = 1
                    caught = int(any(v["claim_id"] == plant["claim_id"] and v["verdict"] == "conflicts"
                                     for v in doc["verdicts"]))
                    earns = bool(caught)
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
