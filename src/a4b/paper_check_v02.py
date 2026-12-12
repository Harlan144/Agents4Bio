"""The one check of a version 0.2 entry: format and identifiers, then quotes against the paper's text, then marks.

usage: python -m a4b.paper_check_v02 <entry_dir> [--text FILE] [--no-fetch] [--json]

The result is ``passed``, ``refused`` or ``not checked``. ``not checked`` means the format is clean and the quotes
could not be checked because no text could be had; it is never reported as passed. Exit codes: 0 passed, 1 refused,
2 not checked, 3 the command was used wrongly (for example, a --text file that does not exist or is empty), 4 the
check itself failed unexpectedly (a traceback goes to stderr). ``--help`` exits 3 as well, since 0 means passed.

The paper's identity is checked against the identifiers the fetched article states about itself (pmcid, and the pmid or
doi when ``paper_id`` is one). A ``--text`` file states none, so the result says its identity was not checked.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
from pathlib import Path
import re
import stat
import sys
import traceback
import unicodedata
from collections.abc import Iterator
from typing import Any, NoReturn

import yaml

from a4b._common import read_regular_file
from a4b.charset import ESCAPED_WHITESPACE, is_forbidden_char
from a4b.completeness import check_completeness
from a4b.confirmations import MAX_CONFIRMATION_YAML_BYTES, entry_confirmation_verdicts
from a4b.grounding import (
    LOCATOR_ANCHOR_WORDS, MAX_ANCHOR_WORDS, PaperLabelSkeletonIndex, canonical_sentence_sha256,
    canonical_short_anchor, canonicalize_sentence, check_closed_access_grounding, check_quote_grounding,
    covered_passage_sources, label_word_runs, normalize_text, paper_free_text_skeleton_index,
    paper_label_skeleton_index, paper_sentence_index, reproduces_paper_free_text_skeleton,
    reproduces_paper_label_skeleton, reproduces_paper_sentence, sentence_locator, sentence_sha256, word_runs,
)
from a4b.normaliser import VERSIONS
from a4b.yaml_bounds import MAX_INT_TEXT, AliasUsed, BoundedSafeLoader, IntTooLong, YamlTooDeep
from a4b.paper_search import (
    QUOTE_STORE_LICENCES, REUSE_LICENCES, SearchError, cc_licence_name, fetch_epmc_licence, reuse_licence,
)
from a4b.paper_text import (
    ArticleRecord, PaperTextError, default_cache_dir, fetch_open_access_article, fetch_open_access_bundle,
    fetch_open_access_record, sentences_path,
)
from a4b.registry import is_non_disease_state_label, is_short_disease_abbreviation
from a4b.schema_v02 import (
    ENTRY_FILES, _default_registry, _schema_dir, check_uniform_schema_version, entry_marks,
    upgrade_v02_to_v03, upgrade_v03_to_v04, validate_entry_docs,
)
from a4b.verification import (
    _SAFE_PAPER_ID_RE,
    derive_claim_verification_status,
    machine_statuses_from_check,
    remove_claim_verifications,
    unverified_claim_ids,
    write_claim_verifications,
)

NEWEST = VERSIONS[-1]

EXIT = {"passed": 0, "refused": 1, "not checked": 2, "error": 4}
USAGE_EXIT = 3
OPEN_ACCESS = "open_access_reuse"
FREE_TO_READ_NO_REUSE = "free_to_read_no_reuse"
CLOSED_ACCESS = "closed_access"
MAX_ENTRY_FILE_BYTES = 5_000_000
MAX_STRING_LENGTH = 4_000
MAX_COLLECTION_ITEMS = 1_000
MAX_NESTING_DEPTH = 16
MAX_TOTAL_NODES = 100_000
EMPTY_SENTENCE_SHA256 = sentence_sha256("")
_SUPP_PREFIX_RE = re.compile(
    r"(?i)\b(?:supplementary|supplemental|additional\s+file(?:\s+\d+)?|appendix|extended\s+data|supporting\s+information)\b"
)
_FIG_TABLE_MENTION_RE = re.compile(
    r"(?i)\b(figures?|figs?\.?|tables?)\s+([0-9][A-Za-z0-9,\s&\-–—.]*?)(?=\s*(?:\band\s+)?\b(?:figures?|figs?\.?|tables?)\b|$)"
)
_LABEL_LINE_RE = re.compile(r"^\[([^\[\]\n]+)\]$", re.MULTILINE)


class UsageError(Exception):
    """The command was used wrongly."""


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def exit(self, status: int = 0, message: str | None = None) -> NoReturn:
        if message:
            sys.stderr.write(message)
        sys.exit(USAGE_EXIT)

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(USAGE_EXIT, f"{self.prog}: error: {message}\n")


_AliasUsed = AliasUsed
_NoAliasLoader = BoundedSafeLoader


def _is_disallowed_char(ch: str) -> bool:
    return is_forbidden_char(ch)


_ESCAPED_WHITESPACE = ESCAPED_WHITESPACE


def _first_disallowed_char(text: str, allow: str = "") -> tuple[int, str] | None:
    """The first character of `text` the gate refuses, except those in `allow`. The raw file allows none; a parsed
    value allows a tab or carriage return, since those can only come from an escape the gate never sees."""
    if not any(_is_disallowed_char(ch) and ch not in allow for ch in set(text)):
        return None
    for idx, ch in enumerate(text):
        if _is_disallowed_char(ch) and ch not in allow:
            return idx, ch
    return None


def _disallowed_char_in_doc(doc: Any, label: str) -> str | None:
    stack: list[tuple[Any, str]] = [(doc, "$")]
    while stack:
        val, path = stack.pop()
        if isinstance(val, str):
            hit = _first_disallowed_char(val, _ESCAPED_WHITESPACE)
            if hit is not None:
                _, ch = hit
                return (
                    f"{label}: {path} contains disallowed control or format character "
                    f"U+{ord(ch):04X} ({unicodedata.name(ch, 'UNKNOWN')})"
                )
        elif isinstance(val, dict):
            for key, item in val.items():
                if isinstance(key, str):
                    hit = _first_disallowed_char(key, _ESCAPED_WHITESPACE)
                    if hit is not None:
                        _, ch = hit
                        return (
                            f"{label}: {path} key contains disallowed control or format character "
                            f"U+{ord(ch):04X} ({unicodedata.name(ch, 'UNKNOWN')})"
                        )
                stack.append((item, f"{path}.{key}"))
        elif isinstance(val, list):
            for i, item in enumerate(val):
                stack.append((item, f"{path}[{i}]"))
    return None


def _read_entry_file(name: str, path: Path) -> tuple[Any, str | None]:
    """(document, problem) for one entry file, refusing a link, a file that is not regular, a file over the size
    limit, disallowed control/BiDi/format characters, and aliases before any object is built."""
    label = f"{name}.yaml"
    try:
        raw = read_regular_file(
            path,
            max_bytes=MAX_ENTRY_FILE_BYTES,
            symlink_error=lambda: ValueError(f"{label}: is a symbolic link, not a regular file"),
            non_regular_error=lambda st: ValueError(
                f"{label}: is a folder, not a file" if stat.S_ISDIR(st.st_mode) else f"{label}: is not a regular file"
            ),
            size_error=lambda _sz: ValueError(f"{label}: is larger than {MAX_ENTRY_FILE_BYTES} bytes"),
        )
    except FileNotFoundError:
        return None, f"{label}: missing"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, f"{label}: is a symbolic link, not a regular file"
        return None, f"{label}: cannot open ({exc.strerror or exc})"
    except ValueError as exc:
        return None, str(exc)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return None, f"{label}: not UTF-8 text (byte {exc.start}: {exc.reason})"
    hit = _first_disallowed_char(text)
    if hit is not None:
        idx, ch = hit
        return None, (
            f"{label}: contains disallowed control or format character "
            f"U+{ord(ch):04X} ({unicodedata.name(ch, 'UNKNOWN')}) at character {idx}"
        )
    try:
        doc = yaml.load(text, Loader=_NoAliasLoader)
    except _AliasUsed:
        return None, f"{label}: YAML aliases are not used in entries; write each value out"
    except (RecursionError, YamlTooDeep):
        return None, f"{label}: nested too deeply"
    except IntTooLong:
        return None, f"{label}: integer longer than {MAX_INT_TEXT} characters"
    except (yaml.YAMLError, ValueError) as exc:
        return None, f"{label}: invalid YAML: {exc}"
    char_problem = _disallowed_char_in_doc(doc, label)
    if char_problem:
        return None, char_problem
    return doc, None


def _load_entry(entry_dir: Path) -> tuple[dict[str, Any], list[str]]:
    if not entry_dir.is_dir():
        return {}, [f"{entry_dir}: not a folder"]
    entry: dict[str, Any] = {}
    problems = []
    for name in ENTRY_FILES:
        path = entry_dir / f"{name}.yaml"
        if name == "links" and not os.path.lexists(path):
            continue
        doc, problem = _read_entry_file(name, path)
        if problem:
            problems.append(problem)
        else:
            entry[name] = doc
    return entry, problems


def _old_format(paper: Any, *, allow_older_v02: bool = False) -> str | None:
    if not isinstance(paper, dict):
        return None
    version = paper.get("schema_version")
    if version == NEWEST or (allow_older_v02 and version in VERSIONS):
        return None
    if isinstance(version, (int, float)) and not isinstance(version, bool) and version == float(NEWEST):
        return f'schema_version is the number {NEWEST}; write it in quotes: schema_version: "{NEWEST}"'
    if version is None:
        return f'paper.yaml states no schema_version; a new entry states schema_version: "{NEWEST}"'
    if isinstance(version, str) and (version in VERSIONS[:-1] or version == "0.1"):
        return f"schema_version is {version!r}, not {NEWEST!r}; an older format is no longer accepted for new entries"
    return f'schema_version is {version!r}, not {NEWEST!r}; a new entry states schema_version: "{NEWEST}"'


def _identifier_problems(paper: dict[str, Any]) -> list[str]:
    pmcid, paper_id = paper.get("pmcid"), paper["paper_id"]
    if pmcid is not None and not re.fullmatch(r"PMC[0-9]+", pmcid):
        return [f"paper.yaml: pmcid {pmcid!r} is not a PMCID (PMC followed by ASCII digits)"]
    if re.match(r"PMC[0-9]", paper_id) and pmcid != paper_id:
        return [f"paper.yaml: paper_id is {paper_id!r} but pmcid is {pmcid!r}; for a paper_id that is a PMCID the pmcid must be the same"]
    pmid = (paper.get("pmid") or "").strip()
    if (match := re.fullmatch(r"(?i)pmid[:_ -]?([0-9]+)", paper_id)) and pmid and pmid != match[1]:
        return [f"paper.yaml: paper_id is {paper_id!r} but pmid is {pmid!r}; for a paper_id that is a PMID the pmid must be the same"]
    doi = re.sub(r"(?i)^(https?://(dx\.)?doi\.org/|doi:)", "", (paper.get("doi") or "").strip())
    if paper_id.startswith("DOI_") and doi and _normalized(doi) != _normalized(re.sub(r"(?i)^doi[:_ -]?", "", paper_id)):
        return [f"paper.yaml: paper_id is {paper_id!r} but doi is {paper['doi']!r}; for a paper_id that is a DOI the doi must be the same"]
    return []


def _licence_problems(paper: dict[str, Any]) -> list[str]:
    if paper["access_status"] != OPEN_ACCESS or reuse_licence(paper.get("license")):
        return []
    names = ", ".join(name.upper() for name in REUSE_LICENCES)
    return [
        f"paper.yaml: access_status is open_access_reuse but license {paper.get('license')!r} is not one of {names}; "
        "write the licence as its short identifier (for example CC-BY-4.0), or use free_to_read_no_reuse"
    ]


def verify_epmc_licence(
    paper: dict[str, Any], epmc_licence: str | None, xml_cc_urls: list[str], origin: str = "Europe PMC",
) -> list[str]:
    """Compare the entry's stated access_status and license against the licence record of `origin` (Europe PMC's
    search record, or the PMC mirror's JSON `license_code`) and the CC URLs of the fetched article XML. A missing or
    unrecognised record refuses."""
    if paper["access_status"] != OPEN_ACCESS:
        return []
    epmc_family = reuse_licence(epmc_licence)
    if epmc_family is None:
        names = ", ".join(name.upper() for name in QUOTE_STORE_LICENCES)
        return [
            f"paper.yaml: {origin} reports licence {epmc_licence!r}, which is not in {names}; "
            "enter this paper as free_to_read_no_reuse (hash-only) instead of open_access_reuse"
        ]
    veto_urls = [
        url for url in xml_cc_urls
        if (name := cc_licence_name(url)) is not None and name not in QUOTE_STORE_LICENCES
    ]
    if veto_urls:
        return [
            f"paper.yaml: fetched article XML declares non-reuse Creative Commons URL(s) {veto_urls}; "
            "enter this paper as free_to_read_no_reuse (hash-only) instead of open_access_reuse"
        ]
    entry_family = reuse_licence(paper.get("license"))
    if entry_family != epmc_family:
        return [
            f"paper.yaml: entry license {paper.get('license')!r} (family {entry_family!r}) does not match "
            f"{origin} licence {epmc_licence!r} (family {epmc_family!r})"
        ]
    return []


def _normalized(value: str) -> str:
    return re.sub(r"[^0-9a-z]", "", value.lower())


def _identity_problems(paper: dict[str, Any], ids: dict[str, str]) -> tuple[list[str], str | None]:
    """(mismatches, why identity cannot be verified) between what the entry states and what the article states."""
    problems: list[str] = []
    unverifiable: str | None = None
    pmcid, paper_id = paper["pmcid"], paper["paper_id"]
    stated = [("pmcid", pmcid, ids.get("pmcid"))]
    if paper_id.startswith("PMC"):
        if paper_id != pmcid:
            stated.append(("pmcid", paper_id, ids.get("pmcid")))
    elif match := re.fullmatch(r"(?i)pmid[:_ -]?([0-9]+)", paper_id):
        stated.append(("pmid", match[1], ids.get("pmid")))
    else:
        stated.append(("doi", re.sub(r"(?i)^doi[:_ -]?", "", paper_id), ids.get("doi")))
    for kind in ("pmid", "doi"):
        field = re.sub(r"(?i)^(https?://(dx\.)?doi\.org/|doi:)", "", (paper.get(kind) or "").strip())
        if field and ids.get(kind) is not None and (kind, field, ids[kind]) not in stated:
            stated.append((kind, field, ids[kind]))
    for kind, entry_value, article_value in stated:
        if article_value is None:
            unverifiable = unverifiable or f"the article states no {kind}, so paper_id {paper_id!r} and pmcid {pmcid!r} cannot be checked against it"
            continue
        same = _normalized(entry_value) == _normalized(article_value) if kind == "doi" else entry_value == article_value
        if not same:
            problems.append(f"the article is {kind} {article_value!r} but the entry names {kind} {entry_value!r}")
    return problems, unverifiable


def _structure_problems(claims: list[dict[str, Any]], access_status: str) -> tuple[list[str], dict[str, int]]:
    problems: list[str] = []
    counts = {"text": 0, "figure": 0, "both": 0}
    for claim in claims:
        cid, rests_on, locator = claim["claim_id"], claim["rests_on"], claim["locator"]
        counts[rests_on] += 1
        if access_status != OPEN_ACCESS and locator.get("quote") is not None:
            problems.append(
                f"{cid}: the paper is {access_status}, which does not permit reuse, so the locator must not hold a quote; "
                "store sentence_sha256 and short_anchor instead"
            )
        if locator.get("sentence_sha256") == EMPTY_SENTENCE_SHA256:
            problems.append(f"{cid}: sentence_sha256 is the fingerprint of an empty sentence")
        if rests_on in ("text", "both") and not ((locator.get("quote") or "").strip() or (locator.get("sentence_sha256") or "").strip()):
            problems.append(f"{cid}: rests_on is {rests_on} but locator has neither quote nor sentence_sha256")
        elif claim.get("claim_type") == "open_question" and not (
            (locator.get("quote") or "").strip() or (locator.get("sentence_sha256") or "").strip()
        ):
            problems.append(
                f"{cid}: open_question must carry text grounding (quote or sentence_sha256) even when rests_on is {rests_on}"
            )
        if rests_on in ("figure", "both") and not (locator.get("figure_or_table") or "").strip():
            problems.append(f"{cid}: rests_on is {rests_on} but locator.figure_or_table is empty")
    return problems, counts


def _empty_fingerprint_problems(entry: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    for disc in entry["claims"].get("discrepancies") or []:
        for statement in disc["statements"]:
            if statement.get("sentence_sha256") == EMPTY_SENTENCE_SHA256:
                problems.append(
                    f"discrepancy {disc['discrepancy_id']}: sentence_sha256 is the fingerprint of an empty sentence"
                )
    for model in entry["experiments"].get("models") or []:
        for disease in model["models_disease"]:
            if disease.get("sentence_sha256") == EMPTY_SENTENCE_SHA256:
                problems.append(
                    f"model {model['model_id']}: models_disease sentence_sha256 is the fingerprint of an empty sentence"
                )
    return problems


def _check_no_reuse_anchor(
    where: str,
    sha: Any,
    anchor: Any,
    why: str,
    anchors: dict[str, str],
    problems: list[str],
    *,
    shared_noun: str = "entries",
    require_fingerprint: bool = False,
) -> None:
    if require_fingerprint and not (isinstance(sha, str) and sha.strip() and isinstance(anchor, str) and anchor.strip()):
        problems.append(f"{where}: {why} it must store sentence_sha256 and short_anchor")
        return
    words = normalize_text(anchor or "").lower()
    if len((anchor or "").split()) > MAX_ANCHOR_WORDS:
        problems.append(f"{where}: {why} short_anchor holds at most {MAX_ANCHOR_WORDS} words")
    if anchor is not None and not sha:
        problems.append(f"{where}: {why} a short_anchor is stored only beside a sentence_sha256")
    elif sha and anchors.setdefault(sha, words) != words:
        problems.append(
            f"{where}: {why} {shared_noun} that share sentence_sha256 {sha[:12]}... share one short_anchor"
        )


def _no_reuse_problems(entry: dict[str, Any]) -> list[str]:
    """The paper's own words held anywhere in an entry whose paper does not permit reuse: a short_anchor that is
    longer than MAX_ANCHOR_WORDS words, has no sentence_sha256 or is one of several for one sentence_sha256, or a
    quote in models_disease or a discrepancy statement from the paper's text."""
    status = entry["paper"]["access_status"]
    why = f"the paper is {status}, which does not permit reuse, so"
    problems: list[str] = []
    anchors: dict[str, str] = {}
    for claim in entry["claims"]["claims"]:
        _check_no_reuse_anchor(
            claim["claim_id"],
            claim["locator"].get("sentence_sha256"),
            claim["locator"].get("short_anchor"),
            why,
            anchors,
            problems,
            shared_noun="claims",
            require_fingerprint=(claim.get("claim_type") == "open_question"),
        )
    for disc in entry["claims"].get("discrepancies") or []:
        where = f"discrepancy {disc['discrepancy_id']}"
        for statement in disc["statements"]:
            if "locator" not in statement or statement.get("read_from_figure"):
                continue
            has_quote = statement.get("quote") is not None
            if has_quote:
                problems.append(
                    f"{where}: {why} a statement from the paper's text must not hold a quote; "
                    "store sentence_sha256 and short_anchor instead"
                )
            _check_no_reuse_anchor(
                where,
                statement.get("sentence_sha256"),
                statement.get("short_anchor"),
                why,
                anchors,
                problems,
                require_fingerprint=not has_quote,
            )
    if entry["claims"].get("citations"):
        problems.append(f"citations: {why} citations, which may hold copied text, must be empty")
    for model in entry["experiments"].get("models") or []:
        where = f"model {model['model_id']}"
        for disease in model["models_disease"]:
            has_quote = disease.get("quote") is not None
            if has_quote:
                problems.append(
                    f"{where}: {why} models_disease must not hold a quote; "
                    "store sentence_sha256 and short_anchor instead"
                )
            _check_no_reuse_anchor(
                where,
                disease.get("sentence_sha256"),
                disease.get("short_anchor"),
                why,
                anchors,
                problems,
                require_fingerprint=not has_quote,
            )
    return problems


_ANCHOR_PATH = re.compile(
    r"claims\.yaml: \$\.(?:claims\[\d+\]\.locator|discrepancies\[\d+\]\.statements\[\d+\])\.short_anchor"
    r"|experiments\.yaml: \$\.models\[\d+\]\.models_disease\[\d+\]\.short_anchor"
    r"|confirmations/[^:]+\.yaml: \$\.confirmations\[\d+\]\.short_anchor"
)
_STRUCTURAL_LABEL_PATH = re.compile(
    r"claims\.yaml: \$\.(?:"
    r"(?:claims\[\d+\]|discrepancies\[\d+\]\.statements\[\d+\])\.locator\.(?:section|figure_or_table)"
    r"|discrepancies\[\d+\]\.statements\[\d+\]\.(?:repository|accession|field)"
    r")"
    r"|experiments\.yaml: \$\.experiments\[\d+\]\.(?:"
    r"locator"
    r"|data_availability\.accession_or_file"
    r"|datasets\[\d+\]\.repository"
    r")"
    r"|confirmations/[^:]+\.yaml: \$\.confirmations\[\d+\]\.section"
)


def _joined_nested(items: list[Any]) -> Iterator[str]:
    def walk(node: Any, want_keys: bool) -> Iterator[str]:
        if isinstance(node, dict):
            for key, val in node.items():
                if want_keys and isinstance(key, str):
                    yield key
                yield from walk(val, want_keys)
        elif isinstance(node, list):
            for elem in node:
                yield from walk(elem, want_keys)
        elif not want_keys and isinstance(node, str):
            yield node

    for want_keys in (False, True):
        parts = [s for item in items for s in walk(item, want_keys)]
        if len(parts) > 1:
            yield " ".join(parts)


_FREE_FORM_CITATIONS_ITEM_RE = re.compile(r"\.citations\[\d+\]$")


def _strings_with_safe_paths(
    value: Any, path: str, safe_path: str | None = None, free_form: bool = False
) -> Iterator[tuple[str, str, str]]:
    if safe_path is None:
        safe_path = path
    if isinstance(value, dict):
        is_free_parent = (
            free_form
            or path.endswith((".qualifiers", ".reported_stats"))
            or bool(_FREE_FORM_CITATIONS_ITEM_RE.search(path))
        )
        for idx, (key, item) in enumerate(value.items(), start=1):
            key_label = f"<key {idx}>" if is_free_parent else str(key)
            next_raw = f"{path}.{key}"
            next_safe = f"{safe_path}.{key_label}"
            if isinstance(key, str):
                yield next_raw, next_safe, key
            yield from _strings_with_safe_paths(item, next_raw, next_safe, is_free_parent)
    elif isinstance(value, list):
        if ".qualifiers" in path or ".reported_stats" in path:
            for joined in _joined_nested(value):
                yield path, safe_path, joined
        elif sum(isinstance(s, str) for s in value) > 1:
            yield path, safe_path, " ".join(s for s in value if isinstance(s, str))
        for index, item in enumerate(value):
            yield from _strings_with_safe_paths(item, f"{path}[{index}]", f"{safe_path}[{index}]", free_form)
    elif isinstance(value, str):
        yield path, safe_path, value


def _strings(value: Any, path: str) -> Iterator[tuple[str, str]]:
    for raw_path, _, text in _strings_with_safe_paths(value, path):
        yield raw_path, text


def _anchor_entries(
    entry: dict[str, Any],
    extra_docs: dict[str, Any] | None = None,
) -> dict[str, tuple[str | None, str]]:
    out: dict[str, tuple[str | None, str]] = {}
    for i, claim in enumerate(entry["claims"].get("claims") or []):
        loc = claim.get("locator") or {}
        if isinstance(loc.get("short_anchor"), str):
            out[f"claims.yaml: $.claims[{i}].locator.short_anchor"] = (loc.get("sentence_sha256"), loc["short_anchor"])
    for i, disc in enumerate(entry["claims"].get("discrepancies") or []):
        for j, st in enumerate(disc.get("statements") or []):
            if isinstance(st.get("short_anchor"), str):
                out[f"claims.yaml: $.discrepancies[{i}].statements[{j}].short_anchor"] = (
                    st.get("sentence_sha256"),
                    st["short_anchor"],
                )
    for i, model in enumerate(entry["experiments"].get("models") or []):
        for j, disease in enumerate(model.get("models_disease") or []):
            if isinstance(disease.get("short_anchor"), str):
                out[f"experiments.yaml: $.models[{i}].models_disease[{j}].short_anchor"] = (
                    disease.get("sentence_sha256"),
                    disease["short_anchor"],
                )
    for rel_name, doc in (extra_docs or {}).items():
        if not isinstance(doc, dict):
            continue
        for i, item in enumerate(doc.get("confirmations") or []):
            if isinstance(item, dict) and isinstance(item.get("short_anchor"), str):
                out[f"{rel_name}: $.confirmations[{i}].short_anchor"] = (
                    item.get("sentence_sha256"),
                    item["short_anchor"],
                )
    return out


def _whole_sentence_problem(display_path: str, status: str) -> str:
    return (
        f"{display_path}: the paper is {status}, which does not permit reuse, so no field may reproduce a whole "
        "sentence of its text; write this in your own words"
    )


def _copied_text_problems(
    entry: dict[str, Any],
    text: str,
    extra_docs: dict[str, Any] | None = None,
) -> list[str]:
    """Every string anywhere in an entry whose paper does not permit reuse that holds more consecutive words of the
    paper's text than a short_anchor may. The paper's title is left out."""
    n = MAX_ANCHOR_WORDS + 1
    status = entry["paper"]["access_status"]
    paper_runs = word_runs(text, n, paper=True)
    paper_free_skels = paper_free_text_skeleton_index(text, n)
    doc_sources: list[tuple[str, Any]] = [(f"{name}.yaml", doc) for name, doc in entry.items()]
    for rel_name, doc in (extra_docs or {}).items():
        doc_sources.append((rel_name, doc))
    raw_and_safe = [
        (path, safe_path, value)
        for doc_label, doc in doc_sources
        for path, safe_path, value in _strings_with_safe_paths(doc, f"{doc_label}: $")
        if path != "paper.yaml: $.title"
    ]
    all_strings = [(path, value) for path, _, value in raw_and_safe]
    safe_paths = {path: safe_path for path, safe_path, _ in raw_and_safe if safe_path != path}
    problems: list[str] = []
    for path, value in all_strings:
        if word_runs(value, n) & paper_runs or reproduces_paper_free_text_skeleton(value, paper_free_skels):
            guidance = "shorten short_anchor" if _ANCHOR_PATH.fullmatch(path) else "write this in your own words"
            problems.append(
                f"{safe_paths.get(path, path)}: the paper is {status}, which does not permit reuse, so no field holds {n} "
                f"or more consecutive words of its text; {guidance}"
            )
    if problems:
        return list(dict.fromkeys(problems))
    paper_label_runs: set[tuple[str, ...]] | None = None
    paper_label_skels: PaperLabelSkeletonIndex | None = None
    for path, value in all_strings:
        if _STRUCTURAL_LABEL_PATH.fullmatch(path):
            if paper_label_runs is None:
                paper_label_runs = label_word_runs(text, n, paper=True)
                paper_label_skels = paper_label_skeleton_index(text, n)
            assert paper_label_skels is not None
            if label_word_runs(value, n) & paper_label_runs or reproduces_paper_label_skeleton(value, paper_label_skels):
                problems.append(
                    f"{safe_paths.get(path, path)}: the paper is {status}, which does not permit reuse, so no field holds {n} "
                    "or more consecutive words of its text; write this in your own words"
                )
    if problems:
        return list(dict.fromkeys(problems))
    anchor_map = _anchor_entries(entry, extra_docs=extra_docs)
    anchors: list[tuple[str, str | None, str]] = []
    other_fields: list[tuple[str, str]] = []
    for path, value in all_strings:
        if _ANCHOR_PATH.fullmatch(path):
            sha, expected = anchor_map.get(path, (None, None))
            if expected is not None and value == expected:
                anchor_map.pop(path)
                anchors.append((path, sha, value))
        else:
            other_fields.append((path, value))
    sentence_index = paper_sentence_index(text)
    for path, value in other_fields:
        if _STRUCTURAL_LABEL_PATH.fullmatch(path):
            if reproduces_paper_sentence(value, sentence_index, structural_label=True):
                problems.append(_whole_sentence_problem(safe_paths.get(path, path), status))
            continue
        if reproduces_paper_sentence(value, sentence_index):
            problems.append(_whole_sentence_problem(safe_paths.get(path, path), status))
    if problems:
        return list(dict.fromkeys(problems))
    safe_other = [(safe_paths.get(path, path), value) for path, value in other_fields]
    for paths in covered_passage_sources(text, anchors, safe_other, LOCATOR_ANCHOR_WORDS, n):
        files = sorted({p.split(":", 1)[0] for p in paths})
        where = ", ".join(files) if files else "entry"
        has_anchor = any(_ANCHOR_PATH.fullmatch(p) for p in paths)
        has_other = any(not _ANCHOR_PATH.fullmatch(p) for p in paths)
        if has_anchor and not has_other:
            problems.append(
                f"{where}: the paper is {status}, which does not permit reuse, so combined short_anchor values "
                f"cannot cover {n} or more consecutive words of its text; use shorter non-overlapping anchors"
            )
        elif has_anchor:
            problems.append(
                f"{where}: the paper is {status}, which does not permit reuse, so combined fields and short_anchor "
                f"values cannot cover {n} or more consecutive words of its text; shorten or reword the non-anchor fields"
            )
        else:
            problems.append(
                f"{where}: the paper is {status}, which does not permit reuse, so combined fields cannot hold {n} "
                "or more consecutive words of its text; write this in your own words"
            )
    return list(dict.fromkeys(problems))


def _check_grounding(
    where: str,
    item: dict[str, Any],
    text: str,
    problems: list[str],
    *,
    quote_kind: str = "quote",
    sha_kind: str = "",
) -> None:
    quote, sha = item.get("quote"), item.get("sentence_sha256")
    if quote and not check_quote_grounding(quote, text):
        problems.append(f"{where}: {quote_kind} not found in the paper: {quote[:70]!r}")
    if sha and not (
        check_closed_access_grounding(sha, item.get("short_anchor"), text)
        or check_closed_access_grounding(sha, item.get("short_anchor"), text, canonical=True)
    ):
        prefix = f"{sha_kind} " if sha_kind else ""
        problems.append(
            f"{where}: no sentence in the paper matches {prefix}sentence_sha256 {sha[:12]}... and its short_anchor"
        )


def _quote_problems(entry: dict[str, Any], text: str) -> list[str]:
    problems: list[str] = []
    for claim in entry["claims"]["claims"]:
        _check_grounding(claim["claim_id"], claim["locator"], text, problems)
    for disc in entry["claims"].get("discrepancies") or []:
        where = f"discrepancy {disc['discrepancy_id']}"
        for statement in disc["statements"]:
            if statement.get("read_from_figure") or "locator" not in statement:
                continue
            _check_grounding(where, statement, text, problems, quote_kind="statement quote")
    for model in entry["experiments"].get("models") or []:
        where = f"model {model['model_id']}"
        for disease in model["models_disease"]:
            _check_grounding(
                where, disease, text, problems, quote_kind="models_disease quote", sha_kind="models_disease"
            )
    return problems


def _read_text_file(path: Path) -> str:
    if not path.is_file():
        raise UsageError(f"{path}: not a file")
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise UsageError(f"{path}: not UTF-8 text (byte {exc.start}: {exc.reason})") from exc
    except OSError as exc:
        raise UsageError(f"{path}: cannot be read: {exc}") from exc
    if not text.strip():
        raise UsageError(f"{path}: the file is empty")
    return text


def _get_text(
    entry: dict[str, Any], text: str | None, fetch: bool, verify_licence: bool = False,
) -> tuple[str | None, str, str | None, ArticleRecord | None]:
    """(text, where it came from, why there is none, the fetched article with its source, identifiers and licence
    inputs). The article is None when the text is given or not fetched."""
    if text is not None:
        return text, "file", None, None
    paper = entry["paper"]
    if paper["access_status"] == CLOSED_ACCESS:
        return None, "none", f"the paper is {paper['access_status']}, so its text is not fetched; pass --text FILE", None
    if not fetch:
        return None, "none", "--no-fetch was given and there is no --text FILE", None
    pmcid = paper.get("pmcid")
    if not pmcid:
        return None, "none", "paper.yaml has no pmcid, so there is nothing to fetch; pass --text FILE", None
    try:
        record = fetch_open_access_bundle(pmcid) if verify_licence else fetch_open_access_record(pmcid, default_cache_dir())
    except PaperTextError as exc:
        return None, "none", f"the text could not be fetched: {exc}", None
    return record.text, record.where, None, record


def _extract_fig_table_refs(text: str) -> set[tuple[str, int]]:
    refs: set[tuple[str, int]] = set()
    for clause in re.split(r"[;]", text):
        for m in _FIG_TABLE_MENTION_RE.finditer(clause):
            last_sep = max(
                clause.rfind(",", 0, m.start()),
                clause.rfind(" and ", 0, m.start()),
                clause.rfind("&", 0, m.start()),
            )
            segment_prefix = clause[last_sep + 1 : m.start()] if last_sep >= 0 else clause[: m.start()]
            if _SUPP_PREFIX_RE.search(segment_prefix):
                continue
            if re.match(r"^\s*[—–-]\s*(?:figure|table)\s+supplement\b", clause[m.end():], re.I):
                continue
            kind = "table" if m.group(1).lower().startswith("table") else "figure"
            for num in re.findall(r"(?<![A-Za-z0-9])([0-9]+)", m.group(2)):
                refs.add((kind, int(num)))
    return refs


def _figure_label_problems(claims: list[dict[str, Any]], text: str) -> list[str]:
    """When the article text includes XML-derived [Figure N]/[Table N] labels, check main figure/table references."""
    available: set[tuple[str, int]] = set()
    for label in _LABEL_LINE_RE.findall(text):
        available |= _extract_fig_table_refs(label)
    if not available:
        return []
    problems: list[str] = []
    for claim in claims:
        if claim["rests_on"] not in ("figure", "both"):
            continue
        fot = (claim["locator"].get("figure_or_table") or "").strip()
        missing = sorted(_extract_fig_table_refs(fot) - available)
        if missing:
            names = ", ".join(f"{kind.title()} {num}" for kind, num in missing)
            problems.append(
                f"{claim['claim_id']}: locator.figure_or_table {fot!r} names {names}, "
                "which does not appear in the article's figure or table labels"
            )
    return problems


def _submission_problems(entry: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    paper = entry["paper"]
    if paper.get("kind") == "review":
        problems.append(
            "paper.yaml: $.kind: 'review' entries are not accepted for submission; "
            "reviews yield no claims (docs/PROCEDURE.md step 1)"
        )
    if not entry["claims"]["claims"]:
        problems.append("claims.yaml: $.claims: at least 1 claim is required; entries with zero claims are not accepted")
    if paper.get("access_status") == OPEN_ACCESS and entry["claims"].get("citations"):
        problems.append("claims.yaml: $.citations: citations are only for review entries, which are not accepted")
    prov = paper.get("provenance")
    contrib = prov.get("contributor") if isinstance(prov, dict) else None
    if isinstance(contrib, str) and not contrib.isprintable():
        problems.append("paper.yaml: $.provenance.contributor: contains non-printable characters")

    total_nodes = 0
    for name, doc in entry.items():
        stack: list[tuple[Any, str, int]] = [(doc, "$", 0)]
        while stack:
            val, path, depth = stack.pop()
            total_nodes += 1
            if total_nodes > MAX_TOTAL_NODES:
                problems.append(f"{name}.yaml: {path}: entry exceeds {MAX_TOTAL_NODES} items")
                return problems
            if depth > MAX_NESTING_DEPTH:
                problems.append(f"{name}.yaml: {path}: nested deeper than {MAX_NESTING_DEPTH} levels")
                return problems
            if isinstance(val, str):
                if len(val) > MAX_STRING_LENGTH:
                    problems.append(
                        f"{name}.yaml: {path}: length {len(val)} exceeds {MAX_STRING_LENGTH} characters"
                    )
            elif isinstance(val, dict):
                if len(val) > MAX_COLLECTION_ITEMS:
                    problems.append(f"{name}.yaml: {path}: has {len(val)} keys (limit {MAX_COLLECTION_ITEMS})")
                    continue
                for k, v in val.items():
                    if isinstance(k, str) and len(k) > MAX_STRING_LENGTH:
                        problems.append(
                            f"{name}.yaml: {path}: key length {len(k)} exceeds {MAX_STRING_LENGTH} characters"
                        )
                    stack.append((v, f"{path}.{k}", depth + 1))
            elif isinstance(val, list):
                if len(val) > MAX_COLLECTION_ITEMS:
                    problems.append(f"{name}.yaml: {path}: has {len(val)} items (limit {MAX_COLLECTION_ITEMS})")
                    continue
                for i, v in enumerate(val):
                    stack.append((v, f"{path}[{i}]", depth + 1))
    return problems


def _format_problems(
    entry: dict[str, Any], file_problems: list[str], *, allow_older_v02: bool = False,
) -> tuple[list[str], dict[str, Any]]:
    old = _old_format(entry.get("paper"), allow_older_v02=allow_older_v02)
    if old:
        return [old], entry
    if file_problems:
        return file_problems, entry
    mixed = check_uniform_schema_version(entry)
    if mixed:
        return mixed, entry
    checked_entry = entry
    if allow_older_v02 and isinstance(checked_entry.get("paper"), dict) and checked_entry["paper"].get("schema_version") == "0.2":
        checked_entry = upgrade_v02_to_v03(checked_entry)
    if allow_older_v02 and isinstance(checked_entry.get("paper"), dict) and checked_entry["paper"].get("schema_version") == "0.3":
        checked_entry = upgrade_v03_to_v04(checked_entry)
    try:
        problems = (
            validate_entry_docs(checked_entry)
            or _submission_problems(checked_entry)
            + _identifier_problems(checked_entry["paper"])
            + _licence_problems(checked_entry["paper"])
        )
        return problems, checked_entry
    except RecursionError:
        return ["entry: nested too deeply"], checked_entry


def _disease_state_marks(entry: dict[str, Any], reg: Any = None) -> list[dict[str, str]]:
    """Non-blocking marks for bare free-text context.disease_state labels that match a MONDO term."""
    candidates: list[tuple[str, str, str]] = []
    for ctx in (entry.get("experiments") or {}).get("contexts") or []:
        if not isinstance(ctx, dict):
            continue
        ctx_id = str(ctx.get("context_id") or "")
        ds = ctx.get("disease_state")
        if isinstance(ds, dict) and not ds.get("id"):
            label = ds.get("label")
            if isinstance(label, str) and not is_non_disease_state_label(label):
                candidates.append((f"context:{ctx_id}", f"context {ctx_id!r}", label))
    if not candidates:
        return []
    if reg is None:
        reg = _default_registry(str(Path(_schema_dir(None)).parents[1]))
    marks: list[dict[str, str]] = []
    for target_id, where, label in candidates:
        term = reg.resolve_disease_label(label)
        if term is not None:
            marks.append({
                "claim_id": target_id,
                "mark": "unlinked_disease_state",
                "sentence": (
                    f"{where} uses bare disease_state label {label!r} without an id; "
                    f"it matches {term['id']} ({term['name']}) in the registry (add id: {term['id']})."
                ),
            })
        elif is_short_disease_abbreviation(label):
            cand = reg.resolve_disease_label(label, allow_short_abbrevs=True)
            if cand is not None:
                marks.append({
                    "claim_id": target_id,
                    "mark": "ambiguous_disease_abbreviation",
                    "sentence": (
                        f"{where} uses bare short abbreviation {label!r} as disease_state without an id; "
                        f"short abbreviations are not auto-linked (matches MONDO exact synonym {cand['id']} "
                        f"{cand['name']!r}; verify the intended disease and add an explicit MONDO id if appropriate)."
                    ),
                })
    return marks


def check_entry(
    entry_dir: Path,
    text_file: Path | None = None,
    fetch: bool = True,
    verify_licence: bool = False,
    *,
    allow_older_v02: bool = False,
    verifications_dir: Path | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "result": "refused", "errors": [], "marks": [], "reason": None,
        "counts": {"text": 0, "figure": 0, "both": 0}, "text_source": "none", "paper_source": "none",
        "identity": "not checked: no text",
        "licence": "not checked", "statements_read_from_figure": 0,
        "verification_status": {},
        "unverified_count": 0,
        "unverified_claim_ids": [],
        "completeness": {"status": "not_checked"},
    }

    def error(kind: str, message: str) -> None:
        out["errors"].append({"kind": kind, "message": message})

    given_text = None if text_file is None else _read_text_file(text_file)
    entry, file_problems = _load_entry(entry_dir)
    format_problems, entry = _format_problems(entry, file_problems, allow_older_v02=allow_older_v02)
    for problem in format_problems:
        error("FORMAT", problem)
    if format_problems:
        if verifications_dir is not None:
            paper_obj = entry.get("paper") if isinstance(entry, dict) else None
            pid = paper_obj.get("paper_id") if isinstance(paper_obj, dict) else None
            if (
                isinstance(pid, str)
                and _SAFE_PAPER_ID_RE.fullmatch(pid)
                and not (entry_dir.parent.parent.name == "papers" and pid != entry_dir.name)
            ):
                remove_claim_verifications(pid, verifications_dir)
        return out
    problems, out["counts"] = _structure_problems(entry["claims"]["claims"], entry["paper"]["access_status"])
    problems += _empty_fingerprint_problems(entry)
    if entry["paper"]["access_status"] != OPEN_ACCESS:
        problems += _no_reuse_problems(entry)
    for problem in problems:
        error("QUOTE", problem)
    out["statements_read_from_figure"] = sum(
        bool(statement.get("read_from_figure"))
        for disc in entry["claims"].get("discrepancies") or [] for statement in disc["statements"]
    )
    text, out["text_source"], out["reason"], record = _get_text(entry, given_text, fetch, verify_licence=verify_licence)
    ids = record.ids if record else None
    xml_cc_urls = record.cc_urls if record else []
    if record:
        out["paper_source"] = record.source
        cache_dir = None if verify_licence else default_cache_dir()
        if cache_dir is not None and entry["paper"].get("pmcid"):
            tsv_path = sentences_path(entry["paper"]["pmcid"], cache_dir.expanduser().resolve())
            if tsv_path.is_file() and not tsv_path.is_symlink():
                out["sentences_tsv"] = str(tsv_path)
    if text is not None and ids is None:
        out["identity"] = "not checked: a --text file states no identifiers to compare"
    elif text is not None:
        mismatches, unverifiable = _identity_problems(entry["paper"], ids)
        for problem in mismatches:
            error("IDENTITY", problem)
        if mismatches:
            out["identity"], text = "mismatch", None
        elif unverifiable:
            out["identity"], out["reason"], text = f"not checked: {unverifiable}", unverifiable, None
        else:
            out["identity"] = "checked against the article's own identifiers"
    if verify_licence and text is not None:
        if ids is None:
            why = "licence cannot be verified when --text FILE is used"
            out["licence"], out["reason"], text = f"not checked: {why}", why, None
        elif record.source.startswith("pmc-mirror:"):
            lic_problems = verify_epmc_licence(entry["paper"], record.licence_code, xml_cc_urls, origin="the PMC mirror")
            for problem in lic_problems:
                error("LICENCE", problem)
            out["licence"] = "mismatch" if lic_problems else "checked against the PMC mirror"
        else:
            try:
                epmc_lic = fetch_epmc_licence(entry["paper"]["pmcid"])
            except SearchError as exc:
                why = f"Europe PMC licence lookup failed: {exc}"
                out["licence"], out["reason"], text = f"not checked: {why}", why, None
            else:
                lic_problems = verify_epmc_licence(entry["paper"], epmc_lic, xml_cc_urls)
                for problem in lic_problems:
                    error("LICENCE", problem)
                out["licence"] = "mismatch" if lic_problems else "checked against Europe PMC"
    if text is not None:
        for problem in _quote_problems(entry, text):
            error("QUOTE", problem)
        for problem in _figure_label_problems(entry["claims"]["claims"], text):
            error("QUOTE", problem)
        if entry["paper"]["access_status"] != OPEN_ACCESS and not out["errors"]:
            for problem in _copied_text_problems(entry, text):
                error("QUOTE", problem)
        try:
            out["completeness"] = check_completeness(entry, text)
        except Exception as exc:
            print(
                f"warning: completeness check failed unexpectedly ({type(exc).__name__})",
                file=sys.stderr,
            )
            out["completeness"] = {"status": "error"}
    out["marks"] = [{"claim_id": c, "mark": m, "sentence": s} for c, m, s in entry_marks(entry)]
    out["marks"].extend(_disease_state_marks(entry))
    if out["completeness"].get("sparse_flag"):
        comp_reasons = out["completeness"].get("reasons") or [
            "entry appears sparse relative to the paper's main figures, tables, or result sentences"
        ]
        out["marks"].append({
            "claim_id": entry["paper"]["paper_id"],
            "mark": "sparse_entry",
            "sentence": "; ".join(comp_reasons),
        })
    conf_verdicts, conf_errors = entry_confirmation_verdicts(entry_dir)
    for conf_err in conf_errors:
        error("CONFIRMATION", conf_err)
    if text is not None and entry["paper"]["access_status"] != OPEN_ACCESS and not conf_errors:
        conf_dir = entry_dir / "confirmations"
        if conf_dir.is_dir() and not conf_dir.is_symlink():
            conf_extra_docs: dict[str, Any] = {}
            for cpath in sorted(conf_dir.glob("*.yaml")):
                if cpath.is_symlink() or not cpath.is_file():
                    continue
                raw_conf = read_regular_file(cpath, max_bytes=MAX_CONFIRMATION_YAML_BYTES)
                conf_extra_docs[f"confirmations/{cpath.name}"] = yaml.load(
                    raw_conf.decode("utf-8"), Loader=_NoAliasLoader
                )
            if conf_extra_docs:
                for problem in _copied_text_problems(entry, text, extra_docs=conf_extra_docs):
                    if "confirmations/" in problem:
                        error("QUOTE", problem)
    if out["errors"]:
        pass
    elif text is None:
        out["result"] = "not checked"
    else:
        out["result"] = "passed"
    machine_statuses = machine_statuses_from_check(entry, out)
    if conf_verdicts:
        out["verification_status"] = {
            qid: derive_claim_verification_status(
                machine_verified=(st == "machine_verified"),
                verdicts=conf_verdicts.get(qid, []),
            )
            for qid, st in machine_statuses.items()
        }
    else:
        out["verification_status"] = machine_statuses
    uv_ids = unverified_claim_ids(out["verification_status"])
    out["unverified_claim_ids"] = uv_ids
    out["unverified_count"] = len(uv_ids)
    if verifications_dir is not None:
        if (
            out["result"] == "passed"
            and entry["paper"]["access_status"] in (OPEN_ACCESS, FREE_TO_READ_NO_REUSE)
            and out["text_source"] in ("fetched", "cache")
        ):
            write_claim_verifications(
                entry_dir,
                verifications_dir,
                out["verification_status"],
                text_source=out["text_source"],
                paper_source=out["paper_source"],
                identity=out["identity"],
            )
        elif (out["result"] == "refused" and out["text_source"] != "file") or (
            entry["paper"]["access_status"] == CLOSED_ACCESS and text_file is None
        ):
            pid = entry["paper"]["paper_id"]
            if not (entry_dir.parent.parent.name == "papers" and pid != entry_dir.name):
                remove_claim_verifications(pid, verifications_dir)
    return out


def print_sentence_locator(pmcid: str, text_file: Path | None, *, canonical: bool = True) -> int:
    """`a4b sentence-locator`: print the locator of the sentence on standard input, found in the text the check would
    use. Exit codes: 0 printed, 1 the words are not one sentence of the text, 2 the text or the sentence could not be
    read."""
    try:
        if not re.fullmatch(r"PMC[0-9]+", pmcid):
            raise UsageError(f"{pmcid!r}: not a PMCID (PMC followed by ASCII digits)")
        raw = sys.stdin.buffer.read(MAX_ENTRY_FILE_BYTES + 1)
        if len(raw) > MAX_ENTRY_FILE_BYTES:
            raise UsageError(f"standard input is larger than {MAX_ENTRY_FILE_BYTES} bytes")
        sentence = raw.decode("utf-8")
        text = _read_text_file(text_file) if text_file else fetch_open_access_article(pmcid, default_cache_dir())[0]
    except (PaperTextError, UsageError, UnicodeDecodeError) as exc:
        print(f"sentence-locator failed: {exc}", file=sys.stderr)
        return 2
    locator = sentence_locator(sentence, text, canonical=canonical)
    if locator is None:
        norm_fn = canonicalize_sentence if canonical else normalize_text
        in_text = bool(norm_fn(sentence)) and norm_fn(sentence) in norm_fn(text)
        found = "are in the text but are not one sentence of it" if in_text else "are not in the text"
        print(
            f"sentence-locator failed: the words given {found}. The check ends a sentence after each '.', '!' or '?' "
            "that a space follows (so also after 'Fig.' or 'et al.'), and at the end of a paragraph, heading, figure or "
            "table label and table row. Give exactly one such sentence, whole.",
            file=sys.stderr,
        )
        return 1
    for key, value in locator.items():
        print(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    return 0


def print_sentence_hash() -> int:
    """`a4b sentence-hash`: print canonical PDF/HTML-normalized `sentence_sha256` and `short_anchor` from stdin."""
    try:
        raw = sys.stdin.buffer.read(MAX_ENTRY_FILE_BYTES + 1)
        if len(raw) > MAX_ENTRY_FILE_BYTES:
            raise UsageError(f"standard input is larger than {MAX_ENTRY_FILE_BYTES} bytes")
        sentence = raw.decode("utf-8")
    except (UsageError, UnicodeDecodeError) as exc:
        print(f"sentence-hash failed: {exc}", file=sys.stderr)
        return 2
    anchor = canonical_short_anchor(sentence)
    if not anchor:
        print("sentence-hash failed: input sentence is empty after canonical normalization", file=sys.stderr)
        return 1
    locator = {"sentence_sha256": canonical_sentence_sha256(sentence), "short_anchor": anchor}
    for key, value in locator.items():
        print(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    return 0


def _say(line: str) -> None:
    encoding = sys.stdout.encoding or "utf-8"
    print(line.encode(encoding, "backslashreplace").decode(encoding))


def _print_result(out: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(out, indent=2))
        return
    for e in out["errors"]:
        _say(f"{e['kind']:<7} {e['message']}")
    for m in out["marks"]:
        _say(f"MARK    {m['claim_id']}: {m['mark']}: {m['sentence']}")
    if out["statements_read_from_figure"]:
        _say(f"NOTE    {out['statements_read_from_figure']} discrepancy statement(s) read from a figure, not matched against the paper's text")
    if out.get("sentences_tsv"):
        _say(f"NOTE    sentences TSV cached at {out['sentences_tsv']}")
    if out["unverified_count"] and out["result"] == "not checked":
        _say(f"NOTE    {out['unverified_count']} unverified claim(s): {', '.join(out['unverified_claim_ids'])}")
    if out["result"] == "not checked":
        _say(f"RESULT: not checked: {out['reason']}")
    elif out["result"] == "refused":
        _say(f"RESULT: refused ({len(out['errors'])} problem(s))")
    else:
        source = "" if out["paper_source"] == "none" else f", {out['paper_source']}"
        _say(f"RESULT: passed (text from {out['text_source']}{source}; paper identity {out['identity']})")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(
        prog="python -m a4b.paper_check_v02", description=__doc__.split("\n\n")[0],
        epilog="Exit codes: 0 passed, 1 refused, 2 not checked, 3 wrong usage or --help, 4 unexpected failure.",
    )
    parser.add_argument("entry_dir", type=Path)
    parser.add_argument("--text", type=Path, default=None, help="the paper's text, as a file; used instead of a fetch")
    parser.add_argument("--no-fetch", action="store_true", help="do not fetch the paper's text")
    parser.add_argument("--verify-licence", action="store_true", help="verify licence against Europe PMC and article XML")
    parser.add_argument("--json", action="store_true", help="print one JSON object")
    parser.add_argument(
        "--verifications-dir",
        type=Path,
        default=None,
        help="directory outside papers/ to write system claim verification artifacts when grounding passes",
    )
    args = parser.parse_args(argv)
    try:
        out = check_entry(
            args.entry_dir,
            args.text,
            fetch=not args.no_fetch,
            verify_licence=args.verify_licence,
            verifications_dir=args.verifications_dir,
        )
    except UsageError as exc:
        print(exc, file=sys.stderr)
        return USAGE_EXIT
    except Exception as exc:
        traceback.print_exc()
        if args.json:
            print(json.dumps({"result": "error", "error_type": type(exc).__name__, "message": str(exc)}, indent=2))
        return EXIT["error"]
    _print_result(out, args.json)
    return EXIT[out["result"]]


if __name__ == "__main__":
    sys.exit(main())
