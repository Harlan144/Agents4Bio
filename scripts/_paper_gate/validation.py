"""Pure scanners, stdlib YAML/provenance/review parsers, file classification, and bare git verification."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile
import unicodedata
from typing import Any

from _paper_gate.common import (
    APP_BOT_ID,
    APP_BOT_LOGIN,
    APPROVE_RE,
    CHECKED_CLAIMS_RE,
    CONFIRMATION_AUTO_MERGE,
    CONFIRMATION_MAX_FILES,
    CONFIRMATION_PATH_RE,
    CONFIRMATION_REL_RE,
    CONFIRMATION_SLOTS,
    DATA_AUTO_MERGE,
    DATA_PATH_RE,
    DATA_RECEIPT_CAP_PER_DAY,
    DATA_RECEIPT_WINDOW_HOURS,
    ENTRY_FILES,
    FileClassification,
    GHOST_USER_ID,
    GHOST_USER_LOGIN,
    GITHUB_ACTIONS_BOT_ID,
    GITHUB_ACTIONS_BOT_LOGIN,
    GateError,
    GitHubAPI,
    GitHubHTTPError,
    MAX_CITATIONS,
    MAX_CLAIMS,
    MAX_CONFIRMATION_YAML_BYTES,
    MAX_DATA_YAML_BYTES,
    MAX_FETCH_BLOB_BYTES,
    MAX_FILE_BYTES,
    MAX_INT_TEXT,
    MAX_PAPER_YAML_LINE_CHARS,
    MAX_PR_BODY_CHARS,
    MAX_PR_COMMITS,
    MAX_PR_FILES,
    MAX_RECEIPTS_SCANNED,
    MAX_REPRO_YAML_BYTES,
    MAX_REPRODUCTION_FILES,
    MAX_REVIEW_YAML_BYTES,
    MAX_STRING_CHARS,
    MAX_YAML_DEPTH,
    PAPER_PATH_RE,
    READ_APP_BOT_ID,
    READ_APP_BOT_LOGIN,
    REPRO_PATH_RE,
    REPRO_REL_RE,
    REPRODUCTION_AUTO_MERGE,
    REVIEW_AUTO_MERGE,
    REVIEW_MAX_AMENDMENTS,
    REVIEW_MAX_FILES,
    REVIEW_PATH_RE,
    REVIEW_REL_RE,
    REVIEW_SLOTS,
    SHA_RE,
    BODY_BLOCKED_RE,
    BODY_PAPER_RE,
    TITLE_PMC_RE,
    _HEX64_RE,
    _YAML_SCALAR_RE,
    _git,
    _is_ghost_user,
)

# ---------------------------------------------------------------- pure checks & scanners


FORBIDDEN_EXTRA_CODEPOINTS = frozenset({0x034F, 0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800})
FORBIDDEN_UNICODE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Zl", "Zp", "Cn"})


def scan_raw_bytes(filename: str, raw: bytes) -> list[str]:
    """Refuse non-UTF-8 and Unicode Cc (except newline), Cf, Cs, Co, Zl, Zp, Cn, variation selectors, and invisible fillers."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [f"{filename}: invalid UTF-8 at byte {exc.start} ({exc.reason})"]
    problems: list[str] = []
    line = 1
    col = 0
    for ch in text:
        if ch == "\n":
            line += 1
            col = 0
            continue
        col += 1
        cp = ord(ch)
        cat = unicodedata.category(ch)
        is_vs = (0xFE00 <= cp <= 0xFE0F) or (0xE0100 <= cp <= 0xE01EF)
        is_extra = cp in FORBIDDEN_EXTRA_CODEPOINTS
        if cat in FORBIDDEN_UNICODE_CATEGORIES or is_vs or is_extra:
            kind = "variation selector" if is_vs else "invisible filler" if is_extra else f"category {cat}"
            problems.append(f"{filename}:{line}:{col}: forbidden character U+{cp:04X} ({kind})")
            if len(problems) >= 10:
                problems.append(f"{filename}: further forbidden characters omitted")
                break
    return problems


def yaml_max_depth(obj: Any, current: int = 0) -> int:
    if isinstance(obj, dict):
        if not obj:
            return current + 1
        return max(yaml_max_depth(v, current + 1) for v in obj.values())
    if isinstance(obj, (list, tuple, set, frozenset)):
        if not obj:
            return current + 1
        return max(yaml_max_depth(v, current + 1) for v in obj)
    return current


def _match_entry_path(path: str) -> tuple[str, str, str] | None:
    """Match a PR path against core entry files, data.yaml, reproductions/<login>.yaml, reviews/<login>.yaml or confirmations/<login>.yaml."""
    if m := PAPER_PATH_RE.fullmatch(path):
        return m.group(1), m.group(2), f"{m.group(3)}.yaml"
    if m := DATA_PATH_RE.fullmatch(path):
        return m.group(1), m.group(2), "data.yaml"
    if m := REPRO_PATH_RE.fullmatch(path):
        return m.group(1), m.group(2), f"reproductions/{m.group(3)}.yaml"
    if m := REVIEW_PATH_RE.fullmatch(path):
        return m.group(1), m.group(2), f"reviews/{m.group(3)}.yaml"
    if m := CONFIRMATION_PATH_RE.fullmatch(path):
        return m.group(1), m.group(2), f"confirmations/{m.group(3)}.yaml"
    return None


def _canonical_yaml_value(obj: Any) -> str:
    """Deterministic text of a parsed YAML value, kept equal to a4b.claims_hash._canonical (a test compares them)."""
    import datetime

    if obj is None:
        return "n"
    if isinstance(obj, bool):
        return f"b{int(obj)}"
    if isinstance(obj, int):
        return f"i{obj:x}"
    if isinstance(obj, float):
        return f"f{obj!r}"
    if isinstance(obj, str):
        return "s" + json.dumps(obj, ensure_ascii=True)
    if isinstance(obj, (datetime.datetime, datetime.date)):
        return f"t{type(obj).__name__}:{obj.isoformat()}"
    if isinstance(obj, bytes):
        return "x" + obj.hex()
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(_canonical_yaml_value(v) for v in obj) + "]"
    if isinstance(obj, (set, frozenset)):
        return "<" + ",".join(sorted(_canonical_yaml_value(v) for v in obj)) + ">"
    if isinstance(obj, dict):
        return "{" + ",".join(sorted(f"{_canonical_yaml_value(k)}:{_canonical_yaml_value(v)}" for k, v in obj.items())) + "}"
    raise GateError(f"cannot canonicalise a {type(obj).__name__}")


def _claims_sort_key(entry: Any) -> tuple[str, str]:
    """The canonical text of an entry's claim_id, then of the whole entry. An entry that is not a mapping or has no
    claim_id sorts after the rest. Text compares with text, so the sort never mixes types."""
    cid = _canonical_yaml_value(entry["claim_id"]) if isinstance(entry, dict) and "claim_id" in entry else "~"
    return cid, _canonical_yaml_value(entry)


def _claims_sorted(doc: Any) -> Any:
    """`doc` with its top-level `claims` list in claim_id order, so reordering the claims is not a content change. A
    document whose `claims` is missing or not a list is left as it is. Any list gets an order, and a missing, non-string
    or repeated claim_id, or an entry that is not a mapping, never raises."""
    if not isinstance(doc, dict) or not isinstance(doc.get("claims"), list):
        return doc
    return {**doc, "claims": sorted(doc["claims"], key=_claims_sort_key)}


def claims_content_sha256(raw: bytes) -> str:
    """sha256 of the canonical form of a parsed claims.yaml: comments, whitespace, quoting, mapping key order and the
    order of the top-level claims do not change it, and the order of every other list does. Equal to
    a4b.claims_hash.claims_content_sha256. Raises GateError when the bytes do not parse,
    or when PyYAML is not installed (the merge job installs nothing and gets the hash from the check job)."""
    try:
        import yaml
    except ImportError as exc:
        raise GateError("PyYAML is required to hash the content of claims.yaml") from exc

    class _Bounded(yaml.SafeLoader):
        """Refuses aliases, nesting deeper than MAX_YAML_DEPTH and int text longer than MAX_INT_TEXT, as
        a4b.yaml_bounds.BoundedSafeLoader does."""

        def __init__(self, stream: Any) -> None:
            super().__init__(stream)
            self._bounded_depth = 0

        def compose_node(self, parent: Any, index: Any) -> Any:
            if self.check_event(yaml.AliasEvent):
                raise GateError("claims.yaml uses a YAML alias")
            nested = self.check_event(yaml.SequenceStartEvent, yaml.MappingStartEvent)
            if nested:
                self._bounded_depth += 1
                if self._bounded_depth > MAX_YAML_DEPTH:
                    raise GateError(f"YAML nesting depth exceeds {MAX_YAML_DEPTH}")
            try:
                node = super().compose_node(parent, index)
            finally:
                if nested:
                    self._bounded_depth -= 1
            if isinstance(node, yaml.ScalarNode) and node.tag == "tag:yaml.org,2002:int" and len(node.value) > MAX_INT_TEXT:
                raise GateError(f"integer longer than {MAX_INT_TEXT} characters")
            return node

    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=_Bounded)
        return hashlib.sha256(_canonical_yaml_value(_claims_sorted(doc)).encode("utf-8")).hexdigest()
    except GateError:
        raise
    except Exception as exc:
        raise GateError(f"claims.yaml cannot be parsed for its content hash: {type(exc).__name__}: {exc}") from exc


_CONTENT_SHA_HINTS: dict[str, str] = {}


def set_checked_claims(value: str | None) -> None:
    """Give the merge job the content hash the check job computed for main's claims.yaml, as `<sha256 of the bytes>:<content
    hash>`. The merge job installs nothing, so it may have no PyYAML. A hint applies only to bytes with that sha256."""
    _CONTENT_SHA_HINTS.clear()
    if value:
        m = CHECKED_CLAIMS_RE.fullmatch(value)
        if not m:
            raise GateError(f"invalid checked claims hash: {value!r}")
        _CONTENT_SHA_HINTS[m.group(1)] = m.group(2)


def _main_content_sha(claims_raw: bytes) -> str:
    """The content hash of claims bytes: the checked hint for these exact bytes if the merge job was given one, else computed."""
    hint = _CONTENT_SHA_HINTS.get(hashlib.sha256(claims_raw).hexdigest())
    return hint if hint is not None else claims_content_sha256(claims_raw)


def _claims_hash_problem(raw: bytes) -> str | None:
    """A refusal reason when claims.yaml cannot be content-hashed. A claims.yaml that cannot be hashed would hold every
    review slot of its paper for good, so it is refused at add and at edit."""
    try:
        claims_content_sha256(raw)
    except GateError as exc:
        return f"claims.yaml: its content cannot be hashed for review freshness, so it is refused ({exc})"
    return None


def _review_text_is_fresh(raw_text: str, raw_sha: str, content_sha: str) -> bool:
    """Whether a review file counts toward the slots. A review carrying `claims_content_sha256` is stale only when that
    is a 64-hex string that differs from the content hash of main's claims.yaml. One without the key is compared on
    `claims_sha256` against the raw hash. A value that is not a readable string never frees a slot."""
    if any(line.startswith("claims_content_sha256:") for line in raw_text.split("\n")):
        got = _top_level_scalar(raw_text, "claims_content_sha256")
        return not (isinstance(got, str) and _HEX64_RE.match(got) and got != content_sha)
    got = _top_level_scalar(raw_text, "claims_sha256")
    return got == raw_sha or not (isinstance(got, str) and _HEX64_RE.match(got))


def _fresh_login_dir_count(folder_dir: Path, dirname: str, max_bytes: int, label: str) -> int:
    """Files in `<folder_dir>/<dirname>` on main that count toward slots (see `_review_text_is_fresh`).

    A file that cannot be read counts as fresh, and so does every file when main's claims.yaml cannot be
    read or parsed, so a bad file never frees a slot.
    """
    sub_dir = folder_dir / dirname
    if not sub_dir.is_dir() or sub_dir.is_symlink():
        return 0
    files = [p for p in sub_dir.iterdir() if p.name.endswith(".yaml")]
    try:
        claims_raw = (folder_dir / "claims.yaml").read_bytes()
        raw_sha = hashlib.sha256(claims_raw).hexdigest()
        content_sha = _main_content_sha(claims_raw)
    except (OSError, GateError) as exc:
        print(f"note: cannot hash the content of {folder_dir.name}/claims.yaml, so every {label} counts as fresh: {exc}", file=sys.stderr)
        return len(files)
    fresh = 0
    for path in files:
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > max_bytes:
                raise OSError
            text = path.read_text(encoding="utf-8")
            fresh += _review_text_is_fresh(text, raw_sha, content_sha)
        except (OSError, UnicodeDecodeError, GateError):
            fresh += 1
    return fresh


def _fresh_review_count(folder_dir: Path) -> int:
    """Review files on main that count toward REVIEW_SLOTS (see `_review_text_is_fresh`)."""
    return _fresh_login_dir_count(folder_dir, "reviews", MAX_REVIEW_YAML_BYTES, "review")


def _fresh_confirmation_count(folder_dir: Path) -> int:
    """Confirmation files on main that count toward CONFIRMATION_SLOTS (see `_review_text_is_fresh`)."""
    return _fresh_login_dir_count(folder_dir, "confirmations", MAX_CONFIRMATION_YAML_BYTES, "confirmation")


def classify_pr_files(
    files: list[dict[str, Any]],
    changed_files_count: int,
    repo_root: Path,
) -> FileClassification:
    """Classify the PR file list across core paper classes and Stage-1 data/reproduction/review classes."""
    if changed_files_count > MAX_PR_FILES or len(files) > MAX_PR_FILES:
        return FileClassification("fail", reasons=[f"pull request changes more than {MAX_PR_FILES} files"])
    if not files:
        return FileClassification("fail", reasons=["pull request has no changed files"])
    if len(files) != changed_files_count:
        return FileClassification(
            "fail",
            reasons=[f"pull request reports {changed_files_count} changed files but API returned {len(files)}"],
        )

    filenames = [str(f.get("filename") or "") for f in files]
    trusted_verif_paths = [
        p
        for f in files
        for p in (str(f.get("filename") or ""), str(f.get("previous_filename") or ""))
        if p and (p.lstrip("./").split("/", 1)[0] == "trusted_verifications")
    ]
    if trusted_verif_paths:
        return FileClassification(
            "fail",
            reasons=[
                "pull request cannot touch trusted_verifications/: "
                + ", ".join(list(dict.fromkeys(trusted_verif_paths))[:5])
            ],
        )
    under_papers = [p for p in filenames if p.startswith("papers/")]
    outside_papers = [p for p in filenames if not p.startswith("papers/")]

    if not under_papers:
        return FileClassification("tooling", reasons=["no paths under papers/; tooling pull request"])
    if outside_papers:
        return FileClassification(
            "fail",
            reasons=[f"mixes paper entry with non-paper path(s): {', '.join(outside_papers[:5])}"],
        )

    folders: set[tuple[str, str]] = set()
    by_name: dict[str, dict[str, Any]] = {}
    statuses: set[str] = set()
    flag_reasons: list[str] = []

    for f in files:
        path = str(f.get("filename") or "")
        prev = f.get("previous_filename")
        status = str(f.get("status") or "")
        statuses.add(status)

        if isinstance(prev, str) and prev:
            if "/reproductions/" in prev or "/confirmations/" in prev or _match_entry_path(prev) is None:
                return FileClassification(
                    "fail",
                    reasons=[f"disallowed rename source path {prev!r}"],
                )
        if "/reproductions/" in path and status in ("removed", "renamed", "modified"):
            return FileClassification(
                "fail",
                reasons=[f"reproduction file {path} cannot be {status!r}; reproductions are append-only"],
            )

        matched = _match_entry_path(path)
        if matched is None:
            return FileClassification(
                "fail",
                reasons=[
                    f"invalid paper entry path {path!r}; expected papers/<PMCID[:7]>/<PMCID>/"
                    "{paper,experiments,claims,data}.yaml, reproductions/<lowercase_login>.yaml, "
                    "reviews/<lowercase_login>.yaml or confirmations/<lowercase_login>.yaml"
                ],
            )
        shard, pmcid, rel_name = matched
        if shard != pmcid[:7]:
            return FileClassification(
                "fail",
                reasons=[f"shard {shard!r} does not match {pmcid[:7]!r} for {pmcid}"],
            )
        if isinstance(prev, str) and prev:
            prev_matched = _match_entry_path(prev)
            if prev_matched is None or prev_matched[:2] != (shard, pmcid):
                return FileClassification(
                    "fail",
                    reasons=[f"rename from {prev!r} to {path!r} crosses folders"],
                )
        if status in ("removed", "renamed"):
            flag_reasons.append(f"file {path} has status {status!r}; deletions and renames need owner")
        elif rel_name.startswith("reviews/") and status not in ("added", "modified"):
            flag_reasons.append(f"review file {path} has status {status!r}; a change of that kind needs owner")
        elif rel_name.startswith("confirmations/") and status != "added":
            flag_reasons.append(f"confirmation file {path} has status {status!r}; a change of that kind needs owner")
        folders.add((shard, pmcid))
        by_name[rel_name] = f

    if len(folders) != 1:
        return FileClassification("fail", reasons=["pull request touches more than one paper folder"])

    shard, pmcid = next(iter(folders))
    rel_folder = f"papers/{shard}/{pmcid}"

    if len(files) > 1 and any(name.startswith("reviews/") and f.get("status") == "modified" for name, f in by_name.items()):
        return FileClassification(
            "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
            reasons=["a review amendment (review_amend rule) must change that one review file and nothing else"],
        )

    if flag_reasons:
        return FileClassification("flag", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=flag_reasons)

    if any(name.startswith("reproductions/") for name in by_name) and not REPRODUCTION_AUTO_MERGE:
        return FileClassification(
            "flag", pmcid=pmcid, shard=shard, folder=rel_folder,
            reasons=["reproduction receipts need owner review"],
        )
    if any(name.startswith("reviews/") for name in by_name) and not REVIEW_AUTO_MERGE and statuses != {"modified"}:
        return FileClassification(
            "flag", pmcid=pmcid, shard=shard, folder=rel_folder,
            reasons=["claim reviews need owner review"],
        )
    if any(name.startswith("confirmations/") for name in by_name) and not CONFIRMATION_AUTO_MERGE:
        return FileClassification(
            "flag", pmcid=pmcid, shard=shard, folder=rel_folder,
            reasons=["second-reader confirmations need owner review"],
        )
    if not DATA_AUTO_MERGE and "data.yaml" in by_name:
        return FileClassification(
            "flag", pmcid=pmcid, shard=shard, folder=rel_folder,
            reasons=["data files need owner review"],
        )

    folder_dir = repo_root / rel_folder
    folder_exists_on_main = folder_dir.exists()
    core_on_main = folder_dir.is_dir() and all((folder_dir / name).is_file() for name in ENTRY_FILES)
    data_path_main = folder_dir / "data.yaml"
    data_exists_on_main = data_path_main.exists() or data_path_main.is_symlink()
    keys = set(by_name)

    if statuses == {"added"}:
        if keys == set(ENTRY_FILES):
            if folder_exists_on_main:
                return FileClassification("fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=[f"{rel_folder} already exists on main"])
            return FileClassification("new", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if keys == set(ENTRY_FILES) | {"data.yaml"}:
            if folder_exists_on_main:
                return FileClassification("fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=[f"{rel_folder} already exists on main"])
            return FileClassification("new_with_data", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if keys == {"data.yaml"}:
            if not core_on_main:
                return FileClassification("fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=[f"{rel_folder} core files do not exist on main"])
            if data_exists_on_main:
                return FileClassification("fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=[f"{rel_folder}/data.yaml already exists on main"])
            return FileClassification("data_add", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if len(keys) == 1 and next(iter(keys)).startswith("reproductions/"):
            if not core_on_main or not data_path_main.is_file():
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"{rel_folder}/data.yaml must exist on main before adding a reproduction"],
                )
            repro_dir = folder_dir / "reproductions"
            if repro_dir.is_symlink() or (repro_dir.exists() and not repro_dir.is_dir()):
                return FileClassification("fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=["reproductions on main must be a regular directory"])
            if repro_dir.is_dir():
                existing = [p for p in repro_dir.iterdir() if p.name.endswith(".yaml")]
                if len(existing) >= MAX_REPRODUCTION_FILES:
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/reproductions already has {len(existing)} files (cap {MAX_REPRODUCTION_FILES})"],
                    )
                new_fname = Path(next(iter(keys))).name
                if any(p.name.lower() == new_fname for p in existing):
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/reproductions/{new_fname} collides with an existing reproduction file"],
                    )
            return FileClassification("reproduction_add", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if len(keys) == 1 and next(iter(keys)).startswith("reviews/"):
            if not core_on_main:
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"{rel_folder} core files do not exist on main; a review needs a merged paper"],
                )
            review_dir = folder_dir / "reviews"
            if review_dir.is_symlink() or (review_dir.exists() and not review_dir.is_dir()):
                return FileClassification("fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=["reviews on main must be a regular directory"])
            if review_dir.is_dir():
                existing = [p for p in review_dir.iterdir() if p.name.endswith(".yaml")]
                if len(existing) >= REVIEW_MAX_FILES:
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/reviews already has {len(existing)} review files; no paper takes more than {REVIEW_MAX_FILES}"],
                    )
                fresh = _fresh_review_count(folder_dir)
                if fresh >= REVIEW_SLOTS:
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/reviews already has {fresh} reviews of the current claims; all {REVIEW_SLOTS} review slots are taken"],
                    )
                new_fname = Path(next(iter(keys))).name
                if any(p.name.lower() == new_fname for p in existing):
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/reviews/{new_fname} collides with an existing review file"],
                    )
            return FileClassification("review_add", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if len(keys) == 1 and next(iter(keys)).startswith("confirmations/"):
            if not core_on_main:
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"{rel_folder} core files do not exist on main; a confirmation needs a merged paper"],
                )
            conf_dir = folder_dir / "confirmations"
            if conf_dir.is_symlink() or (conf_dir.exists() and not conf_dir.is_dir()):
                return FileClassification("fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=["confirmations on main must be a regular directory"])
            if conf_dir.is_dir():
                existing = [p for p in conf_dir.iterdir() if p.name.endswith(".yaml")]
                if len(existing) >= CONFIRMATION_MAX_FILES:
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/confirmations already has {len(existing)} confirmation files; no paper takes more than {CONFIRMATION_MAX_FILES}"],
                    )
                fresh = _fresh_confirmation_count(folder_dir)
                if fresh >= CONFIRMATION_SLOTS:
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/confirmations already has {fresh} confirmations of the current claims; all {CONFIRMATION_SLOTS} confirmation slots are taken"],
                    )
                new_fname = Path(next(iter(keys))).name
                if any(p.name.lower() == new_fname for p in existing):
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/confirmations/{new_fname} collides with an existing confirmation file"],
                    )
            return FileClassification("confirmation_add", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        return FileClassification(
            "fail",
            pmcid=pmcid,
            shard=shard,
            folder=rel_folder,
            reasons=[f"unsupported added file set: {sorted(keys)}"],
        )

    if statuses == {"modified"}:
        if len(keys) == 1 and next(iter(keys)).startswith("reviews/"):
            review_rel = next(iter(keys))
            review_path = folder_dir / review_rel
            if not core_on_main:
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"{rel_folder} core files do not exist on main; a review needs a merged paper"],
                )
            if (folder_dir / "reviews").is_symlink() or review_path.is_symlink() or not review_path.is_file():
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"review amendment target {rel_folder}/{review_rel} is not a regular file on main"],
                )
            return FileClassification("review_amend", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if keys == {"data.yaml"}:
            if not core_on_main or not data_path_main.is_file():
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"data edit target {rel_folder}/data.yaml does not exist on main"],
                )
            if (folder_dir / "reproductions").exists():
                return FileClassification(
                    "flag", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"{rel_folder} has reproduction receipts; a data edit needs owner review"],
                )
            return FileClassification("data_edit", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if 1 <= len(keys) <= 3 and keys.issubset(set(ENTRY_FILES)):
            if not folder_exists_on_main:
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"edit target {rel_folder} does not exist on main"],
                )
            return FileClassification("edit", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        return FileClassification(
            "fail",
            pmcid=pmcid,
            shard=shard,
            folder=rel_folder,
            reasons=[f"unsupported modified file set: {sorted(keys)}"],
        )

    return FileClassification(
        "fail",
        pmcid=pmcid,
        shard=shard,
        folder=rel_folder,
        reasons=[f"unsupported file status combination: {sorted(statuses)}"],
    )


def _norm_doi(value: str | None) -> str | None:
    if not value:
        return None
    s = re.sub(r"(?i)^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value.strip())
    return s.lower() if s else None


def check_paper_yaml_line_lengths(raw_text: str) -> list[str]:
    """Refuse any paper.yaml line longer than MAX_PAPER_YAML_LINE_CHARS."""
    for lineno, line in enumerate(raw_text.splitlines(), 1):
        if len(line) > MAX_PAPER_YAML_LINE_CHARS:
            return [f"paper.yaml:{lineno}: line length {len(line)} exceeds {MAX_PAPER_YAML_LINE_CHARS}-char limit"]
    return []


def extract_paper_ids_regex(raw_text: str) -> dict[str, str | None]:
    """Linear line-by-line scalar extraction from paper.yaml (used by stdlib-only `merge`)."""
    out: dict[str, str | None] = {k: None for k in _YAML_SCALAR_RE}
    found: set[str] = set()
    for line in raw_text.splitlines():
        if not line or ":" not in line or len(line) > MAX_PAPER_YAML_LINE_CHARS:
            continue
        for key, pat in _YAML_SCALAR_RE.items():
            if key in found:
                continue
            m = pat.match(line)
            if not m:
                continue
            rest = m.group(1)
            if "#" in rest:
                rest = rest.split("#", 1)[0]
            rest = rest.strip(" \t")
            if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in ("'", '"'):
                rest = rest[1:-1].strip(" \t")
            if "'" in rest or '"' in rest:
                continue
            out[key] = None if rest in ("", "null", "None", "~") else rest
            found.add(key)
            break
        if len(found) == len(_YAML_SCALAR_RE):
            break
    return out


_YAML_SPECIAL_PLAIN_RE = re.compile(
    r"^(?:y|Y|yes|Yes|YES|n|N|no|No|NO|true|True|TRUE|false|False|FALSE|"
    r"on|On|ON|off|Off|OFF|null|Null|NULL|~|0[oOxXbB][0-9a-fA-F_]+|"
    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|"
    r"\d{4}-\d{2}-\d{2}(?:[Tt ]\d.*)?)$"
)
_YAML_FORBIDDEN_START_CHARS = ("?", "!", "&", "*", "%")


def _strip_yaml_comment_stdlib(text: str) -> str:
    """Strip YAML inline `#` comment only at start or after spaces (never `99#1`)."""
    if text.startswith("#"):
        return ""
    m = re.search(r" +#", text)
    return text[: m.start()] if m else text


def _scan_quoted_end_stdlib(text: str, start: int) -> int:
    """Return index of closing quote matching text[start], or -1 if unclosed on this line."""
    q = text[start]
    i = start + 1
    n = len(text)
    if q == '"':
        while i < n:
            ch = text[i]
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                return i
            i += 1
        return -1
    while i < n:
        if text[i] == "'":
            if i + 1 < n and text[i + 1] == "'":
                i += 2
                continue
            return i
        i += 1
    return -1


def _validate_single_line_value_stdlib(val: str, *, lineno: int) -> None:
    """Refuse tags/anchors/aliases, multiline quoted strings, or multiline flow collections starting at `val`."""
    s = val.lstrip(" ")
    if not s or s.startswith("#"):
        return
    if s[0] in _YAML_FORBIDDEN_START_CHARS:
        raise GateError(f"line {lineno}: YAML directive/tag/anchor/alias/explicit-key syntax is not allowed ({s[0]!r})")
    if s[0] in ("'", '"'):
        end = _scan_quoted_end_stdlib(s, 0)
        if end < 0:
            raise GateError(f"line {lineno}: multiline quoted string is not allowed in YAML")
        trailing = s[end + 1 :].lstrip(" ")
        if trailing and not trailing.startswith("#"):
            raise GateError(f"line {lineno}: unexpected trailing content after quoted YAML scalar")
        return
    if s[0] in ("{", "["):
        depth = 0
        i = 0
        n = len(s)
        while i < n:
            ch = s[i]
            if ch in ("'", '"'):
                end = _scan_quoted_end_stdlib(s, i)
                if end < 0:
                    raise GateError(f"line {lineno}: multiline quoted string inside flow collection")
                i = end + 1
                continue
            if ch == "#" and (i == 0 or s[i - 1] == " "):
                break
            if ch in ("{", "["):
                depth += 1
            elif ch in ("}", "]"):
                depth -= 1
                if depth == 0:
                    return
            i += 1
        if depth > 0:
            raise GateError(f"line {lineno}: multiline flow collection is not allowed in YAML")


def _unquote_yaml_key_stdlib(raw_key: str) -> str:
    k = raw_key.strip(" ")
    if len(k) >= 2 and k[0] == k[-1] and k[0] in ("'", '"'):
        inner = k[1:-1]
        if k[0] == '"':
            if "\\" in inner:
                raise GateError("backslash escapes inside double-quoted YAML keys are not allowed")
            return inner
        return inner.replace("''", "'")
    return k


def _parse_yaml_scalar_stdlib(raw_val: str, *, allow_quoted: bool = True, field_name: str = "value") -> str | None:
    s = raw_val.lstrip(" ")
    if not s or s.startswith("#"):
        return None
    if s[0] in _YAML_FORBIDDEN_START_CHARS:
        raise GateError(f"unsupported YAML syntax in {field_name}: {s!r}")
    if s[0] in ("'", '"'):
        end = _scan_quoted_end_stdlib(s, 0)
        if end < 0:
            raise GateError(f"unclosed quote in {field_name}")
        inner = s[1:end]
        trailing = s[end + 1 :].lstrip(" ")
        if trailing and not trailing.startswith("#"):
            raise GateError(f"unexpected trailing content after quoted {field_name}")
        if not allow_quoted:
            raise GateError(f"{field_name} must not be quoted")
        if s[0] == '"':
            if "\\" in inner:
                raise GateError(f"backslash escapes are not allowed in {field_name}")
            return inner
        return inner.replace("''", "'")
    s = _strip_yaml_comment_stdlib(s).strip(" ")
    if not s:
        return None
    if any(ch in s for ch in ("!", "&", "*", "{", "}", "[", "]", "'", '"')) or s[0] in ("|", ">", "?", "%", "@", "`"):
        raise GateError(f"unsupported YAML syntax in {field_name}: {s!r}")
    if field_name in ("paper_id", "provenance.contributor", "provenance.reviewer") and _YAML_SPECIAL_PLAIN_RE.fullmatch(s):
        raise GateError(f"{field_name} must not be an unquoted YAML boolean/null/number/date scalar ({s!r})")
    return s


def _split_mapping_line_stdlib(stripped: str, *, lineno: int) -> tuple[str, str] | None:
    """Split a mapping line `key: rest` respecting quoted keys; refuse multiline quoted keys."""
    if stripped[0] in ("'", '"'):
        end = _scan_quoted_end_stdlib(stripped, 0)
        if end < 0:
            raise GateError(f"line {lineno}: multiline quoted key/scalar is not allowed in YAML")
        after = stripped[end + 1 :].lstrip(" ")
        if after.startswith(":"):
            if stripped[0] == '"' and "\\" in stripped[1:end]:
                raise GateError(f"line {lineno}: backslash escapes inside double-quoted YAML keys are not allowed")
            return stripped[: end + 1], after[1:]
        return None
    if ":" not in stripped:
        return None
    idx = stripped.find(":")
    return stripped[:idx], stripped[idx + 1 :]


def extract_data_provenance_stdlib(
    raw_text: str,
    *,
    name_key: str = "contributor",
    id_key: str = "contributor_id",
    skip_blocks: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Stdlib-only linear parser extracting top-level paper_id and provenance.{name_key,id_key}.

    Lines under a top-level key named in `skip_blocks` (free-text lists such as a review's verdicts) are not read;
    the key must open a block, and the block ends at the next top-level key.
    """
    for bad, label in (
        ("\r", "carriage return"),
        ("\t", "tab character"),
        ("\x00", "NUL byte"),
        ("\x85", "NEL line break"),
        ("\u2028", "Unicode line separator"),
        ("\u2029", "Unicode paragraph separator"),
        ("\ufeff", "UTF-8 BOM"),
    ):
        if bad in raw_text:
            raise GateError(f"{label} is not allowed in YAML")

    paper_id: str | None = None
    contributor: str | None = None
    contributor_id: int | None = None
    seen_doc_content = False
    seen_doc_end = False
    seen_paper_id = False
    seen_provenance = False
    in_provenance = False
    prov_indent: int | None = None
    seen_contrib = False
    seen_contrib_id = False
    block_scalar_indent: int | None = None
    in_skipped_block = False

    for lineno, line in enumerate(raw_text.split("\n"), 1):
        raw_stripped = line.lstrip(" ")
        stripped = raw_stripped.rstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(raw_stripped)

        if in_skipped_block:
            if indent > 0 or stripped == "-" or stripped.startswith("- "):
                continue
            in_skipped_block = False

        if block_scalar_indent is not None:
            if indent > block_scalar_indent:
                continue
            block_scalar_indent = None

        if stripped == "---" or stripped.startswith("--- "):
            if indent != 0:
                raise GateError(f"line {lineno}: document start marker '---' must be at column 0")
            after_marker = stripped[3:].lstrip(" ")
            if after_marker and not after_marker.startswith("#"):
                raise GateError(f"line {lineno}: unexpected content after '---' document start marker")
            if seen_doc_content:
                raise GateError("multiple YAML documents are not allowed")
            continue
        if stripped == "..." or stripped.startswith("... "):
            if indent != 0:
                raise GateError(f"line {lineno}: document end marker '...' must be at column 0")
            after_marker = stripped[3:].lstrip(" ")
            if after_marker and not after_marker.startswith("#"):
                raise GateError(f"line {lineno}: unexpected content after '...' document end marker")
            seen_doc_end = True
            in_provenance = False
            continue
        if seen_doc_end:
            raise GateError(f"line {lineno}: unexpected YAML content after '...' document end marker")
        seen_doc_content = True

        # Guard every non-block-scalar line against tags, anchors, flow collections, multiline quotes, or nested dashes
        check_target = stripped
        had_seq_dash = False
        while check_target == "-" or check_target.startswith("- "):
            had_seq_dash = True
            check_target = check_target[1:].lstrip(" ")
        if check_target:
            if check_target[0] in _YAML_FORBIDDEN_START_CHARS:
                raise GateError(
                    f"line {lineno}: YAML directive/tag/anchor/alias/explicit-key syntax is not allowed ({check_target[0]!r})"
                )
            if check_target[0] in ("{", "["):
                raise GateError(f"line {lineno}: flow collection syntax is not allowed in YAML")
            kv = _split_mapping_line_stdlib(check_target, lineno=lineno)
            if kv is not None:
                val_part = kv[1].lstrip(" ")
                _validate_single_line_value_stdlib(val_part, lineno=lineno)
                val_clean = _strip_yaml_comment_stdlib(val_part).strip(" ")
                if val_clean and val_clean[0] in ("|", ">"):
                    if not re.fullmatch(r"[|>][+-]?\d*[+-]?", val_clean):
                        raise GateError(f"line {lineno}: unsupported block scalar header {val_clean!r}")
                    block_scalar_indent = indent
            else:
                _validate_single_line_value_stdlib(check_target, lineno=lineno)
                seq_clean = _strip_yaml_comment_stdlib(check_target).strip(" ")
                if had_seq_dash and seq_clean and seq_clean[0] in ("|", ">"):
                    if not re.fullmatch(r"[|>][+-]?\d*[+-]?", seq_clean):
                        raise GateError(f"line {lineno}: unsupported block scalar header {seq_clean!r}")
                    block_scalar_indent = indent

        if indent == 0:
            in_provenance = False
            if stripped.startswith("- ") or stripped == "-":
                continue
            kv0 = _split_mapping_line_stdlib(stripped, lineno=lineno)
            if kv0 is None:
                continue
            raw_key, rest = kv0
            key = _unquote_yaml_key_stdlib(raw_key)
            if key == "paper_id":
                if seen_paper_id:
                    raise GateError("duplicate top-level paper_id")
                seen_paper_id = True
                paper_id = _parse_yaml_scalar_stdlib(rest, field_name="paper_id")
            elif key in skip_blocks:
                if _strip_yaml_comment_stdlib(rest).strip(" "):
                    raise GateError(f"top-level {key} must be a block")
                in_skipped_block = True
            elif key == "provenance":
                if seen_provenance:
                    raise GateError("duplicate top-level provenance block")
                seen_provenance = True
                rest_clean = _strip_yaml_comment_stdlib(rest).strip(" ")
                if rest_clean:
                    raise GateError("top-level provenance must be a block mapping")
                in_provenance = True
                prov_indent = None
            continue

        if not in_provenance:
            continue
        if prov_indent is None:
            prov_indent = indent
        elif indent < prov_indent:
            in_provenance = False
            continue
        elif indent > prov_indent:
            raise GateError("unexpected nested indentation inside provenance block")

        if stripped.startswith("- ") or stripped == "-":
            raise GateError("invalid entry inside provenance block")
        sub_kv = _split_mapping_line_stdlib(stripped, lineno=lineno)
        if sub_kv is None:
            raise GateError("invalid entry inside provenance block")
        sub_key_raw, sub_rest = sub_kv
        sub_key = _unquote_yaml_key_stdlib(sub_key_raw)
        if sub_key == name_key:
            if seen_contrib:
                raise GateError(f"duplicate provenance.{name_key}")
            seen_contrib = True
            contributor = _parse_yaml_scalar_stdlib(sub_rest, field_name=f"provenance.{name_key}")
        elif sub_key == id_key:
            if seen_contrib_id:
                raise GateError(f"duplicate provenance.{id_key}")
            seen_contrib_id = True
            raw_uid = _parse_yaml_scalar_stdlib(
                sub_rest, allow_quoted=False, field_name=f"provenance.{id_key}"
            )
            if raw_uid is None or not re.fullmatch(r"[1-9][0-9]*", raw_uid):
                raise GateError(f"provenance.{id_key} must be a canonical positive integer, got {raw_uid!r}")
            contributor_id = int(raw_uid)

    return {
        "paper_id": paper_id,
        "contributor": contributor,
        "contributor_id": contributor_id,
    }


def _cross_check_data_provenance(raw_bytes: bytes, parsed_doc: Any, *, label: str) -> list[str]:
    """Fail closed if PyYAML (_NoAliasLoader) and extract_data_provenance_stdlib disagree on provenance."""
    if not isinstance(parsed_doc, dict):
        return [f"{label} must be a YAML mapping"]
    prov = parsed_doc.get("provenance")
    if not isinstance(prov, dict):
        return [f"{label} must contain a provenance mapping"]
    py_paper_id = parsed_doc.get("paper_id")
    py_contrib = prov.get("contributor")
    py_uid = prov.get("contributor_id")
    if type(py_paper_id) is not str:
        return [f"{label} paper_id must be a string, got {type(py_paper_id).__name__}"]
    if type(py_contrib) is not str:
        return [f"{label} provenance.contributor must be a string, got {type(py_contrib).__name__}"]
    if type(py_uid) is not int:
        return [f"{label} provenance.contributor_id must be an integer, got {type(py_uid).__name__}"]
    try:
        std = extract_data_provenance_stdlib(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, GateError) as exc:
        return [f"{label} stdlib parser refused YAML: {exc}"]
    if (
        std.get("paper_id") != py_paper_id
        or std.get("contributor") != py_contrib
        or std.get("contributor_id") != py_uid
        or type(std.get("paper_id")) is not str
        or type(std.get("contributor")) is not str
        or type(std.get("contributor_id")) is not int
    ):
        return [
            f"{label} provenance parser mismatch between PyYAML and stdlib parser "
            f"(PyYAML={(py_paper_id, py_contrib, py_uid)!r}, "
            f"stdlib={(std.get('paper_id'), std.get('contributor'), std.get('contributor_id'))!r})"
        ]
    return []


def _extract_paper_ids_yaml(raw_text: str) -> dict[str, str | None]:
    """Parse paper.yaml with PyYAML (used by `gate` to inspect trusted main entries)."""
    import yaml

    doc = yaml.safe_load(raw_text)
    if not isinstance(doc, dict):
        return {k: None for k in _YAML_SCALAR_RE}
    prov = doc.get("provenance")
    contributor = prov.get("contributor") if isinstance(prov, dict) else None

    def _as_str(val: Any) -> str | None:
        if val is None or isinstance(val, (bool, dict, list)):
            return None
        s = str(val).strip()
        return s or None

    return {
        "pmcid": _as_str(doc.get("pmcid")),
        "pmid": _as_str(doc.get("pmid")),
        "doi": _as_str(doc.get("doi")),
        "paper_id": _as_str(doc.get("paper_id")),
        "contributor": _as_str(contributor),
    }


def _extract_paper_ids_yaml_safe(raw_text: str, label: str) -> dict[str, str | None]:
    """Parse paper.yaml with PyYAML, warning and falling back to regex if a stored file is malformed."""
    import yaml

    try:
        return _extract_paper_ids_yaml(raw_text)
    except (yaml.YAMLError, RecursionError) as exc:
        print(
            f"::warning::could not YAML-parse stored {label} ({type(exc).__name__}: {exc}); "
            "falling back to regex scan",
            file=sys.stderr,
        )
        return extract_paper_ids_regex(raw_text)


def find_duplicate_ids_on_main(
    repo_root: Path,
    pmcid: str,
    pmid: str | None,
    doi: str | None,
    *,
    exclude_folder: str | None = None,
    use_yaml: bool = False,
) -> list[str]:
    papers_root = repo_root / "papers"
    if not papers_root.is_dir():
        return []
    if use_yaml:
        import importlib.util

        if importlib.util.find_spec("a4b.gate_index") is not None:
            from a4b.gate_index import CorpusIndex

            idx = CorpusIndex.open_if_fresh(repo_root, exclude_rel_dir=exclude_folder)
            if idx is not None:
                try:
                    return idx.find_duplicate_ids(pmcid, pmid, doi, exclude_folder=exclude_folder)
                finally:
                    idx.close()
    target_pmid = pmid.strip() if isinstance(pmid, str) and pmid.strip() else None
    target_doi = _norm_doi(doi) if isinstance(doi, str) else None
    problems: list[str] = []
    for paper_yaml in sorted(papers_root.rglob("paper.yaml")):
        rel_dir = paper_yaml.parent.relative_to(repo_root).as_posix()
        if exclude_folder and rel_dir == exclude_folder:
            continue
        raw_text = paper_yaml.read_text(encoding="utf-8", errors="replace")
        ids = (
            _extract_paper_ids_yaml_safe(raw_text, f"{rel_dir}/paper.yaml")
            if use_yaml
            else extract_paper_ids_regex(raw_text)
        )
        if ids.get("pmcid") == pmcid or paper_yaml.parent.name == pmcid:
            problems.append(f"duplicate pmcid {pmcid} already exists in {rel_dir}")
        if target_pmid and ids.get("pmid") == target_pmid:
            problems.append(f"duplicate pmid {target_pmid} already exists in {rel_dir}")
        if target_doi and _norm_doi(ids.get("doi")) == target_doi:
            problems.append(f"duplicate doi {target_doi} already exists in {rel_dir}")
    return problems


def parse_approval_comment(comment: dict[str, Any], expected_head_sha: str) -> tuple[bool, str]:
    """Validate an approval comment per ci_trusted_design.md §3.3."""
    created = comment.get("created_at")
    updated = comment.get("updated_at")
    if not created or created != updated:
        return False, "approval comment was edited after creation"
    body = comment.get("body")
    if not isinstance(body, str):
        return False, "approval comment has no body"
    m = APPROVE_RE.fullmatch(body.strip("\r\n"))
    if not m:
        return False, "comment does not match `a4b-approve <40-hex SHA>`"
    if m.group(1) != expected_head_sha:
        return False, "approval SHA does not match current pull request head"
    return True, "ok"


def check_body_rules(body: str | None, pmcid: str, title: str | None = None) -> list[str]:
    """Verify PR body is within length cap, that every PMC id on a `Paper:`/`Review:` line (markdown markers allowed)
    and in the title matches the paper the files touch (`pmcid`), and that the body has no active `Blocked:` reason.
    The files decide the paper, so a body without a `Paper:` line passes."""
    text = body or ""
    if len(text) > MAX_PR_BODY_CHARS:
        return [f"PR body length {len(text)} exceeds {MAX_PR_BODY_CHARS}-char limit"]
    body_ids: list[str] = []
    has_blocked_reason = False
    allowed_blocked = (
        "",
        "no",
        "none",
        "the step, one heading from docs/join.md, and the reason.",
    )
    for paper_line in text.splitlines():
        m_paper = BODY_PAPER_RE.match(paper_line)
        if m_paper:
            body_ids.extend(x.upper() for x in TITLE_PMC_RE.findall(m_paper.group(1)))
    for raw_line in text.split("\n"):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        m_blocked = BODY_BLOCKED_RE.match(line)
        if m_blocked and m_blocked.group(1).strip(" \t").lower() not in allowed_blocked:
            has_blocked_reason = True
    title_ids = [t.upper() for t in TITLE_PMC_RE.findall(title or "")]
    problems: list[str] = []
    other_body = sorted({x for x in body_ids if x != pmcid})
    if other_body:
        problems.append(f"PR body names {', '.join(other_body)} but the files are for {pmcid}")
    other_title = sorted({x for x in title_ids if x != pmcid})
    if other_title:
        problems.append(f"PR title names {', '.join(other_title)} but the files are for {pmcid}")
    if has_blocked_reason:
        problems.append("PR body reports a `Blocked:` reason; resolve it or remove the line / set `Blocked: none`")
    return problems


def _validate_commits_count(pr: dict[str, Any]) -> str | None:
    """Fail closed when the pull request API `commits` count is missing, invalid, or exceeds MAX_PR_COMMITS."""
    commits_count = pr.get("commits")
    if isinstance(commits_count, bool) or not isinstance(commits_count, int) or commits_count <= 0:
        return f"pull request commit count is missing or invalid ({commits_count!r})"
    if commits_count > MAX_PR_COMMITS:
        return f"pull request has {commits_count} commits, above the {MAX_PR_COMMITS}-commit limit"
    return None


def _max_string_len(obj: Any) -> int:
    if isinstance(obj, str):
        return len(obj)
    if isinstance(obj, dict):
        best = 0
        for k, v in obj.items():
            if isinstance(k, str):
                best = max(best, len(k))
            best = max(best, _max_string_len(v))
        return best
    if isinstance(obj, list):
        return max((_max_string_len(v) for v in obj), default=0)
    return 0


def check_soft_limits(
    raw_blobs: dict[str, bytes],
    docs: dict[str, Any],
    *,
    classification: FileClassification | None = None,
) -> list[str]:
    """Check owner-ruled auto-merge limits (400 KB/core file, 400 claims, 2000-char strings, etc.)."""
    reasons: list[str] = []
    kind = classification.kind if classification is not None else None
    check_core = kind in (None, "new", "new_with_data", "edit")

    if check_core:
        for name in ENTRY_FILES:
            raw = raw_blobs.get(name)
            if raw is not None and len(raw) > MAX_FILE_BYTES:
                reasons.append(f"{name} is {len(raw)} bytes, above the {MAX_FILE_BYTES}-byte auto-merge limit")
        claims_doc = docs.get("claims") or {}
        claims_list = claims_doc.get("claims") if isinstance(claims_doc, dict) else []
        if isinstance(claims_list, list) and len(claims_list) > MAX_CLAIMS:
            reasons.append(f"entry has {len(claims_list)} claims, above the {MAX_CLAIMS}-claim auto-merge limit")
        citations = claims_doc.get("citations") if isinstance(claims_doc, dict) else []
        if isinstance(citations, list) and len(citations) > MAX_CITATIONS:
            reasons.append(f"entry has {len(citations)} citations, above the {MAX_CITATIONS}-citation auto-merge limit")
        for stem in ("paper", "experiments", "claims"):
            doc = docs.get(stem)
            if doc is not None:
                max_len = _max_string_len(doc)
                if max_len > MAX_STRING_CHARS:
                    reasons.append(
                        f"{stem}.yaml has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit"
                    )

    if kind in ("new_with_data", "data_add", "data_edit"):
        if "data" not in docs:
            raise GateError(f"missing parsed data.yaml document for classification {kind!r}")
        max_len = _max_string_len(docs["data"])
        if max_len > MAX_STRING_CHARS:
            reasons.append(f"data.yaml has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit")
    if kind == "reproduction_add":
        if classification is None or not classification.files_by_name:
            raise GateError("missing reproduction file classification in check_soft_limits")
        repro_rel = next(iter(classification.files_by_name))
        repro_doc = (docs.get("reproductions") or {}).get(repro_rel)
        if repro_doc is None:
            raise GateError(f"missing parsed {repro_rel} document for reproduction_add")
        max_len = _max_string_len(repro_doc)
        if max_len > MAX_STRING_CHARS:
            reasons.append(
                f"{repro_rel} has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit"
            )
    if kind in ("review_add", "review_amend"):
        if classification is None or not classification.files_by_name:
            raise GateError("missing review file classification in check_soft_limits")
        review_rel = next(iter(classification.files_by_name))
        review_doc = (docs.get("reviews") or {}).get(review_rel)
        if review_doc is None:
            raise GateError(f"missing parsed {review_rel} document for {kind}")
        max_len = _max_string_len(review_doc)
        if max_len > MAX_STRING_CHARS:
            reasons.append(
                f"{review_rel} has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit"
            )
    if kind == "confirmation_add":
        if classification is None or not classification.files_by_name:
            raise GateError("missing confirmation file classification in check_soft_limits")
        conf_rel = next(iter(classification.files_by_name))
        conf_doc = (docs.get("confirmations") or {}).get(conf_rel)
        if conf_doc is None:
            raise GateError(f"missing parsed {conf_rel} document for {kind}")
        max_len = _max_string_len(conf_doc)
        if max_len > MAX_STRING_CHARS:
            reasons.append(
                f"{conf_rel} has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit"
            )
    return reasons



def _validate_rel_in_folder(rel: str) -> int | None:
    """Return hard byte cap for a valid relative path inside a paper folder, or None if disallowed."""
    if rel in ENTRY_FILES:
        return MAX_FETCH_BLOB_BYTES
    if rel == "data.yaml":
        return MAX_DATA_YAML_BYTES
    if REPRO_REL_RE.fullmatch(rel):
        return MAX_REPRO_YAML_BYTES
    if REVIEW_REL_RE.fullmatch(rel):
        return MAX_REVIEW_YAML_BYTES
    if CONFIRMATION_REL_RE.fullmatch(rel):
        return MAX_CONFIRMATION_YAML_BYTES
    return None


def _ls_tree_folder(
    bare: Path,
    rev: str,
    folder: str,
    *,
    with_sizes: bool = False,
) -> tuple[dict[str, tuple[str, str, str, int | None]] | None, list[str]]:
    args = ["ls-tree", "-r"]
    if with_sizes:
        args.append("-l")
    args.extend([rev, "--", f"{folder}/"])
    ls_proc = _git(bare, *args, check=False)
    if ls_proc.returncode != 0:
        return None, [f"git ls-tree failed for {folder} at {rev}"]
    entries: dict[str, tuple[str, str, str, int | None]] = {}
    prefix = f"{folder}/"
    for line in ls_proc.stdout.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        meta, path = line.split("\t", 1)
        parts = meta.split()
        expected_parts = 4 if with_sizes else 3
        if len(parts) != expected_parts:
            return None, [f"unexpected ls-tree line: {line!r}"]
        mode, obj_type, blob_sha = parts[:3]
        if not path.startswith(prefix):
            return None, [f"unexpected tree path {path!r}"]
        rel = path[len(prefix) :]
        max_bytes = _validate_rel_in_folder(rel)
        if max_bytes is None:
            return None, [f"disallowed file path {path!r} inside {folder}"]
        if mode != "100644" or obj_type != "blob":
            return None, [f"{path}: must be a regular blob of mode 100644 (got mode={mode}, type={obj_type})"]
        size: int | None = None
        if with_sizes:
            size_str = parts[3]
            if size_str == "-" or not size_str.isdigit():
                return None, [f"{path}: missing blob size (possibly over {max_bytes} bytes)"]
            size = int(size_str)
            if size > max_bytes:
                return None, [f"{path}: size {size} exceeds hard limit {max_bytes} bytes"]
        entries[rel] = (mode, obj_type, blob_sha, size)
    return entries, []


def fetch_and_verify_blobs(
    remote_url: str,
    pr_number: int,
    head_sha: str,
    classification: FileClassification,
    repo_root: Path,
    *,
    allow_local_remote: bool = False,
) -> tuple[dict[str, bytes] | None, list[str]]:
    """Bare fetch PR head (blobless for graph/diff, then depth-1 blob-limited for folder blobs) and verify."""
    with tempfile.TemporaryDirectory(prefix="a4b_bare_") as tmp:
        bare = Path(tmp) / "bare.git"
        bare.mkdir()
        _git(bare, "init", "--bare", "-q")
        proto_args = [] if allow_local_remote else ["-c", "protocol.file.allow=never"]
        fetch_cmd = [
            *proto_args,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--filter=blob:none",
            remote_url,
            f"refs/pull/{pr_number}/head",
        ]
        proc = _git(bare, *fetch_cmd, check=False, no_lazy_fetch=False)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            return None, [f"bare git fetch failed: {err[:300]}"]

        fetched_sha = _git(bare, "rev-parse", "FETCH_HEAD").stdout.decode("ascii").strip()
        if fetched_sha != head_sha:
            return None, [f"FETCH_HEAD {fetched_sha} does not match expected head SHA {head_sha}"]

        main_fetch = _git(
            bare,
            "-c",
            "protocol.file.allow=always",
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--filter=blob:none",
            str(repo_root),
            "HEAD:refs/heads/trusted_main",
            check=False,
            no_lazy_fetch=False,
        )
        if main_fetch.returncode != 0:
            return None, ["could not load trusted main history for merge-base check"]

        mb_proc = _git(bare, "merge-base", "--all", head_sha, "refs/heads/trusted_main", check=False)
        bases = [line.strip() for line in mb_proc.stdout.decode("ascii", errors="replace").splitlines() if line.strip()]
        if mb_proc.returncode != 0 or not bases:
            shallow = _git(repo_root, "rev-parse", "--is-shallow-repository", check=False)
            if shallow.returncode == 0 and shallow.stdout.decode("ascii", errors="replace").strip() == "true":
                return None, ["main history unavailable (shallow checkout)"]
            return None, ["could not determine merge-base with main; update your branch from main"]
        if len(bases) != 1:
            return None, ["your branch has more than one merge base with main; merge main into it"]
        merge_base = bases[0]

        diff_proc = _git(bare, "diff", "--name-only", "-z", "--no-renames", merge_base, head_sha, check=False)
        if diff_proc.returncode != 0:
            return None, ["could not compute changed paths from git merge-base"]
        git_changed = [p for p in diff_proc.stdout.decode("utf-8", errors="surrogateescape").split("\0") if p]
        api_paths = {str(f.get("filename") or "") for f in classification.files_by_name.values()}
        outside_git = [p for p in git_changed if p not in api_paths]
        if not git_changed or outside_git:
            return None, [
                f"git diff from merge-base touches disallowed path(s): {', '.join(outside_git[:5]) or 'none'}"
            ]
        if set(git_changed) != api_paths:
            return None, ["git diff from merge-base does not match pull request API file list; update your branch from main"]

        api_rel_names = set(classification.files_by_name)
        base_tree: dict[str, tuple[str, str, str, int | None]] = {}
        main_tree: dict[str, tuple[str, str, str, int | None]] = {}

        if classification.kind in ("new", "new_with_data"):
            at_base = _git(bare, "rev-parse", "--verify", f"{merge_base}:{classification.folder}", check=False)
            if at_base.returncode == 0:
                return None, [f"{classification.folder} already exists at merge-base"]
            at_main = _git(bare, "rev-parse", "--verify", f"refs/heads/trusted_main:{classification.folder}", check=False)
            if at_main.returncode == 0:
                return None, [f"{classification.folder} already exists on main"]
        else:
            base_tree_res, base_errs = _ls_tree_folder(bare, merge_base, classification.folder)
            if base_errs or base_tree_res is None:
                return None, base_errs
            main_tree_res, main_errs = _ls_tree_folder(bare, "refs/heads/trusted_main", classification.folder)
            if main_errs or main_tree_res is None:
                return None, main_errs
            base_tree = base_tree_res
            main_tree = main_tree_res

            for name in ENTRY_FILES:
                if name not in base_tree or name not in main_tree:
                    return None, [f"{name}: missing at merge-base or main; update your branch from main"]

            if classification.kind == "data_add":
                if "data.yaml" in base_tree or "data.yaml" in main_tree:
                    return None, ["data.yaml: already exists at merge-base or main; update your branch from main"]
            elif classification.kind in ("data_edit", "reproduction_add"):
                if "data.yaml" not in base_tree or "data.yaml" not in main_tree:
                    return None, ["data.yaml: missing at merge-base or main; update your branch from main"]

            if classification.kind == "reproduction_add":
                new_repro_rel = next(iter(api_rel_names))
                if any(r.lower() == new_repro_rel for r in base_tree) or any(r.lower() == new_repro_rel for r in main_tree):
                    return None, [f"{new_repro_rel}: already exists at merge-base or main; update your branch from main"]

            if classification.kind == "review_add":
                new_review_rel = next(iter(api_rel_names))
                if any(r.lower() == new_review_rel for r in base_tree) or any(r.lower() == new_review_rel for r in main_tree):
                    return None, [f"{new_review_rel}: already exists at merge-base or main; update your branch from main"]

            if classification.kind == "confirmation_add":
                new_conf_rel = next(iter(api_rel_names))
                if any(r.lower() == new_conf_rel for r in base_tree) or any(r.lower() == new_conf_rel for r in main_tree):
                    return None, [f"{new_conf_rel}: already exists at merge-base or main; update your branch from main"]

            for rel, main_meta in main_tree.items():
                base_meta = base_tree.get(rel)
                if base_meta is None or base_meta[2] != main_meta[2]:
                    return None, [f"{rel}: changed on main since this branch diverged; update your branch from main"]
            for rel in base_tree:
                if rel not in main_tree:
                    return None, [f"{rel}: removed on main since this branch diverged; update your branch from main"]

        # Fetch only the tip commit's blobs (bounded by depth=1 and blob:limit).
        head_bare = Path(tmp) / "head_bare.git"
        head_bare.mkdir()
        _git(head_bare, "init", "--bare", "-q")
        head_fetch = _git(
            head_bare,
            *proto_args,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--depth=1",
            f"--filter=blob:limit={MAX_FETCH_BLOB_BYTES}",
            remote_url,
            f"refs/pull/{pr_number}/head",
            check=False,
            no_lazy_fetch=False,
        )
        if head_fetch.returncode != 0:
            err = head_fetch.stderr.decode("utf-8", errors="replace").strip()
            return None, [f"head blob fetch failed: {err[:300]}"]
        head_fetched_sha = _git(head_bare, "rev-parse", "FETCH_HEAD").stdout.decode("ascii").strip()
        if head_fetched_sha != head_sha:
            return None, [f"FETCH_HEAD {head_fetched_sha} does not match expected head SHA {head_sha}"]

        entries, ls_errs = _ls_tree_folder(head_bare, head_sha, classification.folder, with_sizes=True)
        if ls_errs or entries is None:
            return None, ls_errs

        if not set(ENTRY_FILES).issubset(entries):
            return None, [f"{classification.folder}: missing required core files {list(ENTRY_FILES)}"]

        if classification.kind == "new":
            if set(entries) != set(ENTRY_FILES):
                return None, [f"{classification.folder}: expected exact files {list(ENTRY_FILES)}, found {sorted(entries)}"]
        elif classification.kind == "new_with_data":
            expected = set(ENTRY_FILES) | {"data.yaml"}
            if set(entries) != expected:
                return None, [f"{classification.folder}: expected exact files {sorted(expected)}, found {sorted(entries)}"]
        else:
            expected_head = set(main_tree) | api_rel_names
            if set(entries) != expected_head:
                return None, [f"{classification.folder}: head tree {sorted(entries)} does not match expected {sorted(expected_head)}"]
            if classification.kind in ("data_add", "data_edit", "reproduction_add") and "data.yaml" not in entries:
                return None, [f"{classification.folder}: missing data.yaml"]

        repro_entries = [rel for rel in entries if rel.startswith("reproductions/")]
        if len(repro_entries) > MAX_REPRODUCTION_FILES:
            return None, [f"{classification.folder}: has {len(repro_entries)} reproduction files, exceeding cap of {MAX_REPRODUCTION_FILES}"]
        if len({r.lower() for r in repro_entries}) != len(repro_entries):
            return None, [f"{classification.folder}: case-colliding filenames in reproductions/"]

        review_entries = [rel for rel in entries if rel.startswith("reviews/")]
        if len(review_entries) > REVIEW_MAX_FILES:
            return None, [f"{classification.folder}: has {len(review_entries)} review files, exceeding the cap of {REVIEW_MAX_FILES}"]
        if classification.kind == "review_add":
            fresh_on_main = _fresh_review_count(repo_root / classification.folder)
            if fresh_on_main + 1 > REVIEW_SLOTS:
                return None, [f"{classification.folder}: has {fresh_on_main} reviews of the current claims, exceeding the {REVIEW_SLOTS} review slots"]
        if len({r.lower() for r in review_entries}) != len(review_entries):
            return None, [f"{classification.folder}: case-colliding filenames in reviews/"]

        conf_entries = [rel for rel in entries if rel.startswith("confirmations/")]
        if len(conf_entries) > CONFIRMATION_MAX_FILES:
            return None, [f"{classification.folder}: has {len(conf_entries)} confirmation files, exceeding the cap of {CONFIRMATION_MAX_FILES}"]
        if classification.kind == "confirmation_add":
            fresh_on_main = _fresh_confirmation_count(repo_root / classification.folder)
            if fresh_on_main + 1 > CONFIRMATION_SLOTS:
                return None, [f"{classification.folder}: has {fresh_on_main} confirmations of the current claims, exceeding the {CONFIRMATION_SLOTS} confirmation slots"]
        if len({r.lower() for r in conf_entries}) != len(conf_entries):
            return None, [f"{classification.folder}: case-colliding filenames in confirmations/"]

        # Verify API blob SHAs for changed files and main/merge-base SHAs for every unchanged file
        for rel, (_, _, blob_sha, _) in sorted(entries.items()):
            if rel in classification.files_by_name:
                api_sha = classification.files_by_name[rel].get("sha")
                if api_sha and api_sha != blob_sha:
                    return None, [f"{rel}: blob SHA {blob_sha} does not match pull request API SHA {api_sha}"]
            else:
                if rel not in main_tree or main_tree[rel][2] != blob_sha:
                    return None, [f"{rel}: differs from main; update your branch from main"]
                if rel not in base_tree or base_tree[rel][2] != blob_sha:
                    return None, [f"{rel}: differs from merge-base; update your branch from main"]
                main_sha_proc = _git(repo_root, "rev-parse", f"HEAD:{classification.folder}/{rel}", check=False)
                if main_sha_proc.returncode != 0:
                    return None, [f"{rel}: could not resolve blob on main"]
                if blob_sha != main_sha_proc.stdout.decode("ascii").strip():
                    return None, [f"{rel}: differs from main checkout; update your branch from main"]

        # Read blobs with lazy fetch disabled (GIT_NO_LAZY_FETCH=1)
        raw_blobs: dict[str, bytes] = {}
        for rel, (_, _, blob_sha, _) in sorted(entries.items()):
            max_bytes = _validate_rel_in_folder(rel) or MAX_FETCH_BLOB_BYTES
            exists = _git(head_bare, "cat-file", "-e", blob_sha, check=False)
            if exists.returncode != 0:
                return None, [f"{rel}: blob omitted by size filter (exceeds {MAX_FETCH_BLOB_BYTES} bytes)"]
            cat = _git(head_bare, "cat-file", "blob", blob_sha, check=False)
            if cat.returncode != 0:
                return None, [f"{rel}: could not read blob {blob_sha}"]
            if len(cat.stdout) > max_bytes:
                return None, [f"{rel}: blob size {len(cat.stdout)} exceeds hard limit {max_bytes} bytes"]
            raw_blobs[rel] = cat.stdout

        return raw_blobs, []



_BATCH_BRANCH_PREFIX = "bot/batch-merge-"
_TRAILER_CONTRIB_DETECT_RE = re.compile(r"^[ \t]*A4B-Contributor-Id[ \t]*:", re.IGNORECASE)
_TRAILER_SOURCE_PR_DETECT_RE = re.compile(r"^[ \t]*A4B-Source-PR[ \t]*:", re.IGNORECASE)
_TRAILER_CONTRIB_VALID_RE = re.compile(r"^A4B-Contributor-Id:[ \t]*([1-9][0-9]{0,19})[ \t]*$")
_TRAILER_SOURCE_PR_VALID_RE = re.compile(r"^A4B-Source-PR:[ \t]*#([1-9][0-9]{0,19})[ \t]*$")
_DISALLOWED_TRAILER_ACTOR_IDS = frozenset({
    GHOST_USER_ID,
    APP_BOT_ID,
    GITHUB_ACTIONS_BOT_ID,
    READ_APP_BOT_ID,
})
_BOT_LOGINS = frozenset({
    APP_BOT_LOGIN,
    GITHUB_ACTIONS_BOT_LOGIN,
    READ_APP_BOT_LOGIN,
})


def _read_commit_message(repo_root: Path, commit_sha: str) -> str | None:
    proc = _git(repo_root, "log", "-1", "--format=%B", commit_sha, "--", check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="replace")


def _has_batch_attribution_trailers(commit_msg: str) -> bool:
    for line in commit_msg.replace("\r\n", "\n").split("\n"):
        if _TRAILER_CONTRIB_DETECT_RE.match(line) or _TRAILER_SOURCE_PR_DETECT_RE.match(line):
            return True
    return False


def _parse_batch_attribution_trailers(commit_msg: str) -> tuple[int, int] | None:
    paragraphs: list[list[str]] = []
    current: list[str] = []
    for line in commit_msg.replace("\r\n", "\n").split("\n"):
        if line.strip(" \t") == "":
            if current:
                paragraphs.append(current)
                current = []
        else:
            current.append(line)
    if current:
        paragraphs.append(current)
    if not paragraphs:
        return None
    lines = paragraphs[-1]
    contrib_indices: list[int] = []
    source_pr_indices: list[int] = []
    for idx, line in enumerate(lines):
        if _TRAILER_CONTRIB_DETECT_RE.match(line):
            contrib_indices.append(idx)
        if _TRAILER_SOURCE_PR_DETECT_RE.match(line):
            source_pr_indices.append(idx)
    if len(contrib_indices) != 1 or len(source_pr_indices) != 1:
        return None
    for idx in (contrib_indices[0], source_pr_indices[0]):
        if idx + 1 < len(lines) and lines[idx + 1].startswith((" ", "\t")) and lines[idx + 1].strip():
            return None
    c_match = _TRAILER_CONTRIB_VALID_RE.fullmatch(lines[contrib_indices[0]])
    p_match = _TRAILER_SOURCE_PR_VALID_RE.fullmatch(lines[source_pr_indices[0]])
    if not c_match or not p_match:
        return None
    contributor_id = int(c_match.group(1))
    orig_pr = int(p_match.group(1))
    if contributor_id <= 0 or contributor_id in _DISALLOWED_TRAILER_ACTOR_IDS or orig_pr <= 0:
        return None
    return contributor_id, orig_pr


def _is_known_bot_or_ghost_user(user: Any) -> bool:
    if not isinstance(user, dict) or _is_ghost_user(user):
        return True
    if user.get("type") == "Bot":
        return True
    uid = user.get("id")
    if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
        return True
    if uid in _DISALLOWED_TRAILER_ACTOR_IDS:
        return True
    login = user.get("login")
    if isinstance(login, str) and (login.lower() == GHOST_USER_LOGIN or login.lower() in _BOT_LOGINS):
        return True
    return False


def lookup_original_contributor_id(api: GitHubAPI, repo_root: Path, path_or_folder: str) -> int | None:
    """Find the numeric GitHub user.id of the merged PR whose merge_commit_sha added target YAML on main.

    The history is followed across exact renames only (`-M100%`) along first-parent `main`, so a folder move
    is not read as the file's first add, non-first-parent branch commits are skipped, and a new file that merely
    resembles an existing one is not read as its copy. A file added more than once (deleted and re-added) is
    ambiguous and returns None.

    When the adding commit came from a trusted batch-merge PR authored by `APP_BOT_ID` on `bot/batch-merge-*`,
    resolve the original contributor from the unique `A4B-Contributor-Id` and `A4B-Source-PR` trailers,
    cross-checked against `api.get_pr(orig_pr)["user"]["id"]`.
    """
    rel_path = path_or_folder if path_or_folder.endswith(".yaml") else f"{path_or_folder}/paper.yaml"
    proc = _git(
        repo_root,
        "log",
        "--first-parent",
        "--follow",
        "-M100%",
        "--diff-filter=A",
        "--format=%H",
        "--",
        rel_path,
        check=False,
    )
    if proc.returncode != 0:
        return None
    adds = proc.stdout.decode("ascii", errors="replace").split()
    if len(adds) != 1 or not SHA_RE.fullmatch(adds[0]):
        return None
    commit_sha = adds[0]
    pulls = api.list_commit_pulls(commit_sha)
    merged_prs = [
        p for p in pulls
        if isinstance(p, dict) and p.get("merged_at") and p.get("merge_commit_sha") == commit_sha
    ]
    if len(merged_prs) != 1:
        return None
    pr = merged_prs[0]
    user = pr.get("user")
    if not isinstance(user, dict) or _is_ghost_user(user):
        return None
    uid = user.get("id")
    if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
        return None

    head = pr.get("head")
    head_ref = head.get("ref") if isinstance(head, dict) else None
    login = user.get("login")
    is_bot_actor = (
        uid in (APP_BOT_ID, GITHUB_ACTIONS_BOT_ID, READ_APP_BOT_ID)
        or user.get("type") == "Bot"
        or (isinstance(login, str) and login.lower() in _BOT_LOGINS)
    )

    if is_bot_actor:
        if uid != APP_BOT_ID or user.get("type") != "Bot":
            return None
        if not isinstance(login, str) or login.lower() != APP_BOT_LOGIN:
            return None
        base = pr.get("base")
        if not isinstance(base, dict) or base.get("ref") != "main":
            return None
        if not isinstance(head, dict):
            return None
        head_repo = head.get("repo")
        if not isinstance(head_repo, dict) or head_repo.get("full_name") != api.repo:
            return None
        if not isinstance(head_ref, str) or not head_ref.startswith(_BATCH_BRANCH_PREFIX):
            return None

        commit_msg = _read_commit_message(repo_root, commit_sha)
        if commit_msg is None:
            return None
        parsed = _parse_batch_attribution_trailers(commit_msg)
        if parsed is None:
            return None
        contributor_id, orig_pr = parsed
        if pr.get("number") is not None and orig_pr == pr.get("number"):
            return None
        try:
            orig_pr_obj = api.get_pr(orig_pr)
        except GitHubHTTPError as exc:
            if exc.status_code in (404, 410, 422):
                return None
            raise
        if not isinstance(orig_pr_obj, dict):
            return None
        if orig_pr_obj.get("number") not in (None, orig_pr):
            return None
        orig_user = orig_pr_obj.get("user")
        if _is_known_bot_or_ghost_user(orig_user):
            return None
        if orig_user.get("id") != contributor_id:
            return None
        return contributor_id

    head_repo = head.get("repo") if isinstance(head, dict) else None
    if (
        isinstance(head_repo, dict)
        and head_repo.get("full_name") == api.repo
        and isinstance(head_ref, str)
        and (head_ref.startswith(_BATCH_BRANCH_PREFIX) or head_ref == "trusted-verifications/update")
    ):
        return None
    commit_msg = _read_commit_message(repo_root, commit_sha)
    if commit_msg is None or _has_batch_attribution_trailers(commit_msg):
        return None
    return uid



def _is_approver(comment: dict[str, Any], owner: str, expected_contributor_id: int | None) -> bool:
    c_user = comment.get("user") or {}
    c_id = c_user.get("id")
    c_login = c_user.get("login")
    is_owner = (isinstance(c_login, str) and c_login == owner) or comment.get("author_association") == "OWNER"
    is_orig = expected_contributor_id is not None and not _is_ghost_user(c_user) and c_id == expected_contributor_id
    return bool(is_orig or is_owner)


def _check_data_provenance_matches_author(
    paper_id: Any,
    contributor: Any,
    contributor_id: Any,
    *,
    label: str,
    expected_pmcid: str,
    author_login: str,
    author_id: int,
) -> list[str]:
    problems: list[str] = []
    if paper_id != expected_pmcid:
        problems.append(f"{label} paper_id {paper_id!r} must equal {expected_pmcid!r}")
    if not isinstance(contributor, str) or contributor.lower() != author_login.lower():
        problems.append(
            f"{label} provenance.contributor {contributor!r} must equal pull request author {author_login!r}"
        )
    if isinstance(contributor_id, bool) or contributor_id != author_id:
        problems.append(
            f"{label} provenance.contributor_id {contributor_id!r} must equal pull request author id {author_id}"
        )
    return problems


def _self_reproduction_reason(
    author_login: str,
    author_id: int,
    data_owner_id: int | None,
    main_data_contributor: Any,
    main_data_contributor_id: Any,
) -> str | None:
    if data_owner_id is not None and author_id == data_owner_id:
        return f"self-reproduction refused: contributor id {author_id} matches data.yaml owner"
    if not isinstance(main_data_contributor_id, bool) and main_data_contributor_id is not None and author_id == main_data_contributor_id:
        return f"self-reproduction refused: contributor id {author_id} matches data.yaml provenance.contributor_id"
    if isinstance(main_data_contributor, str) and author_login.lower() == main_data_contributor.lower():
        return f"self-reproduction refused: contributor {author_login!r} matches data.yaml provenance.contributor"
    return None



def count_receipts_by_id(repo_root: Path, holder_id: int) -> int:
    """Count reproductions/*.yaml files added to main in the last day whose contributor_id is `holder_id`."""
    proc = _git(
        repo_root, "log", f"--since={DATA_RECEIPT_WINDOW_HOURS} hours ago", "--diff-filter=A", "--name-only",
        "--format=@%H", "--", "papers",
    )
    commit = ""
    receipts: list[tuple[str, str]] = []
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        if line.startswith("@") and SHA_RE.fullmatch(line[1:]):
            commit = line[1:]
        elif commit and REPRO_PATH_RE.fullmatch(line):
            receipts.append((commit, line))
    if len(receipts) > MAX_RECEIPTS_SCANNED:
        raise GateError(f"{len(receipts)} receipts were added to main in {DATA_RECEIPT_WINDOW_HOURS} h; too many to count")
    count = 0
    for commit, rel in receipts:
        blob = _git(repo_root, "show", f"{commit}:{rel}").stdout.decode("utf-8")
        if extract_data_provenance_stdlib(blob)["contributor_id"] == holder_id:
            count += 1
    return count


def _receipt_cap_problem(repo_root: Path, holder_id: int) -> str | None:
    if count_receipts_by_id(repo_root, holder_id) >= DATA_RECEIPT_CAP_PER_DAY:
        return (
            f"reproduction cap reached: contributor id {holder_id} already has {DATA_RECEIPT_CAP_PER_DAY} "
            f"receipts merged in the last {DATA_RECEIPT_WINDOW_HOURS} h"
        )
    return None


def _top_level_scalar(raw_text: str, key: str) -> str | None:
    """The first column-0 `key: value` scalar of a YAML file with quotes and a trailing comment removed."""
    pat = re.compile(rf"^{re.escape(key)}:[ \t]*(.*)$")
    for line in raw_text.split("\n"):
        if len(line) > MAX_PAPER_YAML_LINE_CHARS:
            continue
        m = pat.match(line)
        if not m:
            continue
        rest = m.group(1).split("#", 1)[0].strip(" \t")
        if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in ("'", '"'):
            rest = rest[1:-1].strip(" \t")
        if "'" in rest or '"' in rest:
            return None
        return rest or None
    return None


def _extract_reader_identity_stdlib(raw_text: str, *, skip_block: str) -> dict[str, Any]:
    """paper_id, provenance.reviewer, provenance.reviewer_id, claims_sha256 and claims_content_sha256, stdlib only."""
    ident = extract_data_provenance_stdlib(raw_text, name_key="reviewer", id_key="reviewer_id", skip_blocks=(skip_block,))
    return {
        "paper_id": ident["paper_id"],
        "reviewer": ident["contributor"],
        "reviewer_id": ident["contributor_id"],
        "claims_sha256": _top_level_scalar(raw_text, "claims_sha256"),
        "claims_content_sha256": _top_level_scalar(raw_text, "claims_content_sha256"),
    }


def extract_review_identity_stdlib(raw_text: str) -> dict[str, Any]:
    """paper_id, provenance.reviewer, provenance.reviewer_id, claims_sha256 and claims_content_sha256 of a review file, stdlib only."""
    return _extract_reader_identity_stdlib(raw_text, skip_block="verdicts")


def extract_confirmation_identity_stdlib(raw_text: str) -> dict[str, Any]:
    """paper_id, provenance.reviewer, provenance.reviewer_id, claims_sha256 and claims_content_sha256 of a confirmation file, stdlib only."""
    return _extract_reader_identity_stdlib(raw_text, skip_block="confirmations")


def _reader_identity_problems(
    raw_text: str,
    *,
    label: str,
    pmcid: str,
    author_login: str,
    author_id: int,
    claims_raw: bytes,
    skip_block: str,
    stale_hint: str,
) -> list[str]:
    """Check a review/confirmation file's identity fields against the pull request event, never the other way round."""
    try:
        ident = _extract_reader_identity_stdlib(raw_text, skip_block=skip_block)
    except GateError as exc:
        return [f"{label} stdlib parser refused YAML: {exc}"]
    problems: list[str] = []
    if ident["paper_id"] != pmcid:
        problems.append(f"{label} paper_id {ident['paper_id']!r} must equal {pmcid!r}")
    reviewer = ident["reviewer"]
    if not isinstance(reviewer, str) or reviewer.lower() != author_login.lower():
        problems.append(f"{label} provenance.reviewer {reviewer!r} must equal pull request author {author_login!r}")
    if ident["reviewer_id"] != author_id:
        problems.append(
            f"{label} provenance.reviewer_id {ident['reviewer_id']!r} must equal pull request author id {author_id}"
        )
    if not (isinstance(ident["claims_sha256"], str) and _HEX64_RE.match(ident["claims_sha256"])):
        problems.append(f"{label} claims_sha256 must be 64 lowercase hex characters")
    try:
        content = _main_content_sha(claims_raw)
    except GateError as exc:
        problems.append(f"{label} cannot check claims_content_sha256: {exc}")
    else:
        if ident["claims_content_sha256"] != content:
            problems.append(
                f"{label} claims_content_sha256 does not match the content of the claims.yaml on main; {stale_hint}"
            )
    return problems


def _review_identity_problems(
    raw_text: str, *, label: str, pmcid: str, author_login: str, author_id: int, claims_raw: bytes,
) -> list[str]:
    return _reader_identity_problems(
        raw_text,
        label=label,
        pmcid=pmcid,
        author_login=author_login,
        author_id=author_id,
        claims_raw=claims_raw,
        skip_block="verdicts",
        stale_hint="run a4b review-template again and redo the review",
    )


def _confirmation_identity_problems(
    raw_text: str, *, label: str, pmcid: str, author_login: str, author_id: int, claims_raw: bytes,
) -> list[str]:
    return _reader_identity_problems(
        raw_text,
        label=label,
        pmcid=pmcid,
        author_login=author_login,
        author_id=author_id,
        claims_raw=claims_raw,
        skip_block="confirmations",
        stale_hint="run a4b confirm-template again and redo the confirmation",
    )



def _confirmation_main_side(
    api: GitHubAPI, repo_root: Path, cls: FileClassification, author_login: str, author_id: int,
) -> tuple[str, list[str], int | None]:
    """Main-side checks for confirmations: access_status, no self-confirmation, slots, and one per account."""
    folder_dir = repo_root / cls.folder
    paper_text = (folder_dir / "paper.yaml").read_text(encoding="utf-8", errors="replace")
    fails: list[str] = []
    flags: list[str] = []

    access = _top_level_scalar(paper_text, "access_status")
    if access not in ("free_to_read_no_reuse", "closed_access"):
        flags.append(
            f"access_status is {access!r}; confirmations are for paywalled or non-reuse papers; owner review"
        )

    contributor = extract_paper_ids_regex(paper_text).get("contributor")
    if not contributor:
        fails.append(f"{cls.folder}/paper.yaml names no provenance.contributor")
    elif contributor.lower() == author_login.lower():
        fails.append(f"self-confirmation refused: {author_login!r} is the paper's contributor")

    owner_id = lookup_original_contributor_id(api, repo_root, cls.folder)
    if owner_id is None:
        flags.append("the account that added this paper could not be identified, so self-confirmation cannot be ruled out; owner review")
    elif owner_id == author_id:
        fails.append(f"self-confirmation refused: contributor id {author_id} added this paper")

    data_path = folder_dir / "data.yaml"
    if data_path.is_symlink() or (data_path.exists() and not data_path.is_file()):
        fails.append(f"{cls.folder}/data.yaml must be a regular file")
    elif data_path.exists():
        try:
            d_prov = extract_data_provenance_stdlib(data_path.read_text(encoding="utf-8"))
        except (GateError, UnicodeDecodeError) as exc:
            fails.append(f"main {cls.folder}/data.yaml cannot be read: {exc}")
        else:
            if d_prov["contributor_id"] == author_id:
                fails.append(f"self-confirmation refused: contributor id {author_id} matches data.yaml provenance.contributor_id")
            if isinstance(d_prov["contributor"], str) and d_prov["contributor"].lower() == author_login.lower():
                fails.append(f"self-confirmation refused: {author_login!r} matches data.yaml provenance.contributor")

    conf_dir = folder_dir / "confirmations"
    if conf_dir.is_symlink() or (conf_dir.exists() and not conf_dir.is_dir()):
        fails.append("confirmations on main must be a regular directory")
    elif conf_dir.is_dir():
        existing = sorted(p for p in conf_dir.iterdir() if p.name.endswith(".yaml"))
        if len(existing) >= CONFIRMATION_MAX_FILES:
            fails.append(f"{cls.folder}/confirmations already has {len(existing)} confirmation files; no paper takes more than {CONFIRMATION_MAX_FILES}")
        fresh = _fresh_confirmation_count(folder_dir)
        if fresh >= CONFIRMATION_SLOTS:
            fails.append(f"{cls.folder}/confirmations already has {fresh} confirmations of the current claims; all {CONFIRMATION_SLOTS} confirmation slots are taken")
        for path in existing:
            rel = f"confirmations/{path.name}"
            if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_CONFIRMATION_YAML_BYTES:
                fails.append(f"main {cls.folder}/{rel} must be a regular file of at most {MAX_CONFIRMATION_YAML_BYTES} bytes")
                continue
            try:
                ident = extract_confirmation_identity_stdlib(path.read_text(encoding="utf-8"))
            except (GateError, UnicodeDecodeError) as exc:
                fails.append(f"main {cls.folder}/{rel} cannot be read: {exc}")
                continue
            if ident["reviewer_id"] == author_id or (
                isinstance(ident["reviewer"], str) and ident["reviewer"].lower() == author_login.lower()
            ):
                fails.append(f"one confirmation per account: {rel} was already added by this account")
                continue
            adder_id = lookup_original_contributor_id(api, repo_root, f"{cls.folder}/{rel}")
            if adder_id == author_id:
                fails.append(f"one confirmation per account: {rel} was already added by contributor id {author_id}")
            elif adder_id is None:
                flags.append(f"the account that added {rel} could not be identified; owner review")

    if fails:
        return "fail", fails, owner_id
    if flags:
        return "flag", flags, owner_id
    return "ok", [], owner_id


def _review_main_side(
    api: GitHubAPI, repo_root: Path, cls: FileClassification, author_login: str, author_id: int, *, amend: bool = False,
) -> tuple[str, list[str], int | None]:
    """Rules that read main: access status, no self-review, one review per account. Returns (ok|flag|fail, reasons, paper contributor id).

    With `amend`, no review file is added, so the slot, file cap, one-review-per-account and collision rules are skipped."""
    folder_dir = repo_root / cls.folder
    paper_text = (folder_dir / "paper.yaml").read_text(encoding="utf-8", errors="replace")
    fails: list[str] = []
    flags: list[str] = []

    access = _top_level_scalar(paper_text, "access_status")
    if access != "open_access_reuse":
        flags.append(f"access_status is {access!r}; a review stores quotes, so only open_access_reuse papers take reviews")

    contributor = extract_paper_ids_regex(paper_text).get("contributor")
    if not contributor:
        fails.append(f"{cls.folder}/paper.yaml names no provenance.contributor")
    elif contributor.lower() == author_login.lower():
        fails.append(f"self-review refused: {author_login!r} is the paper's contributor")

    owner_id = lookup_original_contributor_id(api, repo_root, cls.folder)
    if owner_id is None:
        flags.append("the account that added this paper could not be identified, so self-review cannot be ruled out; owner review")
    elif owner_id == author_id:
        fails.append(f"self-review refused: contributor id {author_id} added this paper")

    data_path = folder_dir / "data.yaml"
    if data_path.is_symlink():
        fails.append(f"{cls.folder}/data.yaml must be a regular file")
    elif data_path.exists() and not data_path.is_file():
        fails.append(f"{cls.folder}/data.yaml must be a regular file")
    elif data_path.exists():
        try:
            d_prov = extract_data_provenance_stdlib(data_path.read_text(encoding="utf-8"))
        except (GateError, UnicodeDecodeError) as exc:
            fails.append(f"main {cls.folder}/data.yaml cannot be read: {exc}")
        else:
            if d_prov["contributor_id"] == author_id:
                fails.append(f"self-review refused: contributor id {author_id} matches data.yaml provenance.contributor_id")
            if isinstance(d_prov["contributor"], str) and d_prov["contributor"].lower() == author_login.lower():
                fails.append(f"self-review refused: {author_login!r} matches data.yaml provenance.contributor")

    review_dir = folder_dir / "reviews"
    if review_dir.is_symlink() or (review_dir.exists() and not review_dir.is_dir()):
        fails.append("reviews on main must be a regular directory")
    elif review_dir.is_dir() and not amend:
        existing = sorted(p for p in review_dir.iterdir() if p.name.endswith(".yaml"))
        if len(existing) >= REVIEW_MAX_FILES:
            fails.append(f"{cls.folder}/reviews already has {len(existing)} review files; no paper takes more than {REVIEW_MAX_FILES}")
        fresh = _fresh_review_count(folder_dir)
        if fresh >= REVIEW_SLOTS:
            fails.append(f"{cls.folder}/reviews already has {fresh} reviews of the current claims; all {REVIEW_SLOTS} review slots are taken")
        for path in existing:
            rel = f"reviews/{path.name}"
            if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_REVIEW_YAML_BYTES:
                fails.append(f"main {cls.folder}/{rel} must be a regular file of at most {MAX_REVIEW_YAML_BYTES} bytes")
                continue
            try:
                ident = extract_review_identity_stdlib(path.read_text(encoding="utf-8"))
            except (GateError, UnicodeDecodeError) as exc:
                fails.append(f"main {cls.folder}/{rel} cannot be read: {exc}")
                continue
            if ident["reviewer_id"] == author_id or (
                isinstance(ident["reviewer"], str) and ident["reviewer"].lower() == author_login.lower()
            ):
                fails.append(f"one review per account: {rel} was already added by this account")
                continue
            adder_id = lookup_original_contributor_id(api, repo_root, f"{cls.folder}/{rel}")
            if adder_id == author_id:
                fails.append(f"one review per account: {rel} was already added by contributor id {author_id}")
            elif adder_id is None:
                flags.append(f"the account that added {rel} could not be identified; owner review")

    if fails:
        return "fail", fails, owner_id
    if flags:
        return "flag", flags, owner_id
    return "ok", [], owner_id


_REVIEW_RAW_CHANGE_RE = re.compile(r":[0-7]{6} [0-7]{6} ([0-9a-f]{40,64}) ([0-9a-f]{40,64}) (A|M|D|T|R\d+)")


def _parse_review_changes_raw(raw_stdout: bytes, *, label: str) -> list[tuple[str, str, str, str, bool, str, str]]:
    """Parse `git log --first-parent -m -M --no-abbrev --raw -z --format=@%H %P` stdout; raise GateError on unparsable records."""
    parts = raw_stdout.decode("utf-8", errors="replace").split("\0")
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
                raise GateError(f"unexpected git log commit header while counting {label}: {tok[:120]!r}")
            commit, _, parents = header.partition(" ")
            merge = len(parents.split()) > 1
            i += 1
            continue
        meta = tok[1:] if tok.startswith("\n") else tok
        match = _REVIEW_RAW_CHANGE_RE.fullmatch(meta)
        if not match or not commit:
            raise GateError(f"unexpected git log entry while counting {label}: {tok[:120]!r}")
        old_oid, new_oid, status = match.groups()
        if status.startswith("R"):
            if i + 2 >= len(parts):
                raise GateError(f"truncated git log rename entry while counting {label}: {tok[:120]!r}")
            old_path, new_path = parts[i + 1], parts[i + 2]
            changes.append((commit, status, new_path, old_path, merge, old_oid, new_oid))
            i += 3
        else:
            if i + 1 >= len(parts):
                raise GateError(f"truncated git log path entry while counting {label}: {tok[:120]!r}")
            path = parts[i + 1]
            changes.append((commit, status, path, "", merge, old_oid, new_oid))
            i += 2
    return changes


def _review_amendment_count(repo_root: Path, rel_path: str, merges: list[str] | None = None) -> int:
    """How many commits on main's first-parent line changed the review file now at `rel_path` after it was added: a squash
    commit counts once and a merge commit counts once however many commits its branch held. The file is followed back
    across exact moves (R100), same-filename edited moves (R<100, which also count as a modification), cross-folder
    copy-then-delete or delete-then-readd of the same blob, and a deletion and re-add at the same path keeps earlier
    changes. This is the walk and the rule of a4b.reviews.review_file_changes and trace_review_files, which find the
    first filing that scores the review; the gate keeps its own copy (merge runs with the standard library only) and a
    test holds the two equal. With `merges` given, each merge commit (two or more parents) among the changes followed for
    the file (A, M and R*) is appended to it: a merge on main's line can hide changes from this count. Anything from a
    pull request is never read."""
    shallow = _git(repo_root, "rev-parse", "--is-shallow-repository", check=False)
    if shallow.returncode == 0 and shallow.stdout.decode("ascii", errors="replace").strip() == "true":
        raise GateError("main history unavailable (shallow checkout), so the amendments of a review cannot be counted")
    proc = _git(
        repo_root, "log", "--first-parent", "-m", "-M", "--no-abbrev", "--raw", "-z", "--format=@%H %P", "HEAD", "--",
        ":(top,glob)**/reviews/*.yaml", check=False,
    )
    if proc.returncode != 0:
        raise GateError(f"git log failed while counting the amendments of {rel_path}: {proc.stderr.decode('utf-8', errors='replace').strip()[:300]}")
    changes = _parse_review_changes_raw(proc.stdout, label=rel_path)
    deletes_by_oid: dict[str, list[tuple[int, str]]] = {}
    for idx, (_, status, p, old, _, old_oid, _) in enumerate(changes):
        if status == "D" and old_oid:
            deletes_by_oid.setdefault(old_oid, []).append((idx, p))
        elif status.startswith("R") and status != "R100" and old_oid and old.rsplit("/", 1)[-1] != p.rsplit("/", 1)[-1]:
            deletes_by_oid.setdefault(old_oid, []).append((idx, old))
    consumed: set[int] = set()
    path, count = rel_path, 0
    for idx, (commit, status, p, old, merge, _, new_oid) in enumerate(changes):
        if p != path:
            continue
        if merge and status != "D" and merges is not None:
            merges.append(commit)
        if status == "R100":
            path = old
        elif status.startswith("R"):
            if old.rsplit("/", 1)[-1] == p.rsplit("/", 1)[-1]:
                path = old
                count += 1
            else:
                candidates = [
                    (d_idx, d_path)
                    for d_idx, d_path in deletes_by_oid.get(new_oid, ())
                    if d_idx not in consumed and d_path != p
                ]
                if candidates:
                    d_idx, d_path = min(candidates, key=lambda item: (abs(item[0] - idx), item[0]))
                    consumed.add(d_idx)
                    path = d_path
        elif status == "A":
            candidates = [
                (d_idx, d_path)
                for d_idx, d_path in deletes_by_oid.get(new_oid, ())
                if d_idx not in consumed and d_path != p
            ]
            if candidates:
                d_idx, d_path = min(candidates, key=lambda item: (abs(item[0] - idx), item[0]))
                consumed.add(d_idx)
                path = d_path
        elif status == "M":
            count += 1
    return count


def _amendment_main_side(repo_root: Path, cls: FileClassification, author_id: int) -> tuple[str, list[str]]:
    """Review amendment rules that read only main: same reviewer, the REVIEW_AUTO_MERGE switch, no merge commit in the
    review's history, the amendment limit and freshness. Returns (ok|flag|fail, reasons), checked in that order."""
    review_rel = next(iter(cls.files_by_name))
    review_path = repo_root / cls.folder / review_rel
    try:
        if review_path.stat().st_size > MAX_REVIEW_YAML_BYTES:
            return "fail", [f"main {cls.folder}/{review_rel} is larger than {MAX_REVIEW_YAML_BYTES} bytes"]
        ident = extract_review_identity_stdlib(review_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, GateError) as exc:
        return "fail", [f"main {cls.folder}/{review_rel} cannot be read: {exc}"]
    if ident["reviewer_id"] != author_id:
        return "fail", [f"only the reviewer may amend a review: {review_rel} was filed by another account"]
    if not REVIEW_AUTO_MERGE:
        return "flag", ["claim reviews need owner review"]
    merges: list[str] = []
    count = _review_amendment_count(repo_root, f"{cls.folder}/{review_rel}", merges)
    if merges:
        return "fail", [
            f"the history of {review_rel} on main holds a merge commit ({merges[0][:12]}), so its amendments cannot be "
            "counted; the owner must look"
        ]
    if count >= REVIEW_MAX_AMENDMENTS:
        return "fail", [
            f"{review_rel} has already been amended {count} times; a review takes at most {REVIEW_MAX_AMENDMENTS} amendments"
        ]
    try:
        claims_raw = (repo_root / cls.folder / "claims.yaml").read_bytes()
        content = _main_content_sha(claims_raw)
    except (OSError, GateError) as exc:
        return "fail", [f"claims.yaml on main cannot be hashed ({exc})"]
    if ident["claims_sha256"] != hashlib.sha256(claims_raw).hexdigest() or ident["claims_content_sha256"] != content:
        return "fail", [
            "the entry changed after the review: this review is of an older version of the claims, so it cannot be amended; "
            "file a new review if a slot is free"
        ]
    return "ok", []


def _amendment_identity_problems(old_text: str, new_text: str, *, label: str, pmcid: str, author_id: int) -> list[str]:
    """What a review amendment may not change: the file's schema version, paper, both claims hashes and the reviewer."""
    try:
        old, new = extract_review_identity_stdlib(old_text), extract_review_identity_stdlib(new_text)
    except GateError as exc:
        return [f"{label} stdlib parser refused YAML: {exc}"]
    problems: list[str] = []
    if new["reviewer_id"] != author_id:
        problems.append(f"only the reviewer may amend a review: {label} provenance.reviewer_id {new['reviewer_id']!r} is not the pull request author id {author_id}")
    if new["paper_id"] != pmcid:
        problems.append(f"{label} paper_id {new['paper_id']!r} must equal {pmcid!r}")
    for key in ("paper_id", "reviewer", "reviewer_id", "claims_sha256", "claims_content_sha256"):
        if new[key] != old[key]:
            problems.append(f"an amendment cannot change {key}: {label} has {new[key]!r}, the landed review has {old[key]!r}")
    old_schema, new_schema = _top_level_scalar(old_text, "schema_version"), _top_level_scalar(new_text, "schema_version")
    if new_schema != old_schema:
        problems.append(f"an amendment cannot change schema_version: {label} has {new_schema!r}, the landed review has {old_schema!r}")
    return problems

