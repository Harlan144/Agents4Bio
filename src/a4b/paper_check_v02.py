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

from a4b.charset import ESCAPED_WHITESPACE, is_forbidden_char
from a4b.grounding import (
    LOCATOR_ANCHOR_WORDS, MAX_ANCHOR_WORDS, check_closed_access_grounding, check_quote_grounding,
    covers_consecutive_words, normalize_text, sentence_locator, sentence_sha256, word_runs,
)
from a4b.normaliser import VERSIONS
from a4b.yaml_bounds import MAX_INT_TEXT, AliasUsed, BoundedSafeLoader, IntTooLong, YamlTooDeep
from a4b.paper_search import (
    QUOTE_STORE_LICENCES, REUSE_LICENCES, SearchError, cc_licence_name, fetch_epmc_licence, reuse_licence,
)
from a4b.paper_text import PaperTextError, default_cache_dir, fetch_open_access_article, fetch_open_access_bundle
from a4b.schema_v02 import (
    ENTRY_FILES, check_uniform_schema_version, entry_marks, upgrade_v02_to_v03, validate_entry_docs,
)

NEWEST = VERSIONS[-1]

EXIT = {"passed": 0, "refused": 1, "not checked": 2, "error": 4}
USAGE_EXIT = 3
OPEN_ACCESS = "open_access_reuse"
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
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return None, f"{label}: missing"
    if stat.S_ISLNK(mode):
        return None, f"{label}: is a symbolic link, not a regular file"
    if stat.S_ISDIR(mode):
        return None, f"{label}: is a folder, not a file"
    if not stat.S_ISREG(mode):
        return None, f"{label}: is not a regular file"
    with open(path, "rb") as handle:
        raw = handle.read(MAX_ENTRY_FILE_BYTES + 1)
    if len(raw) > MAX_ENTRY_FILE_BYTES:
        return None, f"{label}: is larger than {MAX_ENTRY_FILE_BYTES} bytes"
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
    if version == NEWEST or (allow_older_v02 and version == "0.2"):
        return None
    if isinstance(version, (int, float)) and not isinstance(version, bool) and version == float(NEWEST):
        return f'schema_version is the number {NEWEST}; write it in quotes: schema_version: "{NEWEST}"'
    if version is None:
        return f'paper.yaml states no schema_version; a new entry states schema_version: "{NEWEST}"'
    if isinstance(version, str) and version in VERSIONS[:-1]:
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


def verify_epmc_licence(paper: dict[str, Any], epmc_licence: str | None, xml_cc_urls: list[str]) -> list[str]:
    """Compare the entry's stated access_status and license against Europe PMC's own record and XML CC URLs."""
    if paper["access_status"] != OPEN_ACCESS:
        return []
    epmc_family = reuse_licence(epmc_licence)
    if epmc_family is None:
        names = ", ".join(name.upper() for name in QUOTE_STORE_LICENCES)
        return [
            f"paper.yaml: Europe PMC reports licence {epmc_licence!r}, which is not in {names}; "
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
            f"Europe PMC licence {epmc_licence!r} (family {epmc_family!r})"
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
        if rests_on in ("figure", "both") and not (locator.get("figure_or_table") or "").strip():
            problems.append(f"{cid}: rests_on is {rests_on} but locator.figure_or_table is empty")
    return problems, counts


def _no_reuse_problems(entry: dict[str, Any]) -> list[str]:
    """The paper's own words held anywhere but a claim's locator.quote, in an entry whose paper does not permit
    reuse: a short_anchor that is longer than MAX_ANCHOR_WORDS words, has no sentence_sha256 or is one of several for
    one sentence_sha256, a models_disease quote, and a discrepancy statement quoted from the paper's text."""
    status = entry["paper"]["access_status"]
    why = f"the paper is {status}, which does not permit reuse, so"
    problems: list[str] = []
    anchors: dict[str, str] = {}
    for claim in entry["claims"]["claims"]:
        sha, anchor = claim["locator"].get("sentence_sha256"), claim["locator"].get("short_anchor")
        words = normalize_text(anchor or "").lower()
        if len((claim["locator"].get("short_anchor") or "").split()) > MAX_ANCHOR_WORDS:
            problems.append(f"{claim['claim_id']}: {why} short_anchor holds at most {MAX_ANCHOR_WORDS} words")
        if anchor is not None and not sha:
            problems.append(f"{claim['claim_id']}: {why} a short_anchor is stored only beside a sentence_sha256")
        elif sha and anchors.setdefault(sha, words) != words:
            problems.append(
                f"{claim['claim_id']}: {why} claims that share sentence_sha256 {sha[:12]}... share one short_anchor"
            )
    for disc in entry["claims"].get("discrepancies") or []:
        if any("locator" in s and not s.get("read_from_figure") for s in disc["statements"]):
            problems.append(
                f"discrepancy {disc['discrepancy_id']}: {why} a statement quoted from its text cannot be stored"
            )
    if entry["claims"].get("citations"):
        problems.append(f"citations: {why} citations, which may hold copied text, must be empty")
    for model in entry["experiments"].get("models") or []:
        if model["models_disease"]:
            problems.append(f"model {model['model_id']}: {why} models_disease, which stores a quote, must be empty")
    return problems


_ANCHOR_PATH = re.compile(r"claims\.yaml: \$\.claims\[\d+\]\.locator\.short_anchor")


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


def _strings(value: Any, path: str) -> Iterator[tuple[str, str]]:
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                yield f"{path}.{key}", key
            yield from _strings(item, f"{path}.{key}")
    elif isinstance(value, list):
        if ".qualifiers" in path or ".reported_stats" in path:
            for joined in _joined_nested(value):
                yield path, joined
        elif sum(isinstance(s, str) for s in value) > 1:
            yield path, " ".join(s for s in value if isinstance(s, str))
        for index, item in enumerate(value):
            yield from _strings(item, f"{path}[{index}]")
    elif isinstance(value, str):
        yield path, value


def _copied_text_problems(entry: dict[str, Any], text: str) -> list[str]:
    """Every string anywhere in an entry whose paper does not permit reuse that holds more consecutive words of the
    paper's text than a short_anchor may. The paper's title is left out."""
    n = MAX_ANCHOR_WORDS + 1
    paper_runs = word_runs(text, n, paper=True)
    problems = [
        f"{path}: the paper is {entry['paper']['access_status']}, which does not permit reuse, so no field holds {n} "
        "or more consecutive words of its text; write this in your own words"
        for name, doc in entry.items()
        for path, value in _strings(doc, f"{name}.yaml: $")
        if path != "paper.yaml: $.title" and word_runs(value, n) & paper_runs
    ]
    if problems:
        return list(dict.fromkeys(problems))
    status = entry["paper"]["access_status"]
    all_strings = [
        (path, value)
        for name, doc in entry.items()
        for path, value in _strings(doc, f"{name}.yaml: $")
        if path != "paper.yaml: $.title"
    ]
    anchor_runs = {
        run
        for path, value in all_strings
        if _ANCHOR_PATH.fullmatch(path)
        for run in word_runs(value, LOCATOR_ANCHOR_WORDS)
    }
    other_runs = {
        run
        for path, value in all_strings
        if not _ANCHOR_PATH.fullmatch(path)
        for run in word_runs(value, LOCATOR_ANCHOR_WORDS)
    }
    if covers_consecutive_words(text, anchor_runs, LOCATOR_ANCHOR_WORDS, n):
        problems.append(
            f"claims.yaml: the paper is {status}, which does not permit reuse, so combined short_anchor values "
            f"cannot cover {n} or more consecutive words of its text; write this in your own words"
        )
    if covers_consecutive_words(text, other_runs, LOCATOR_ANCHOR_WORDS, n):
        problems.append(
            f"entry: the paper is {status}, which does not permit reuse, so combined fields cannot hold {n} "
            "or more consecutive words of its text; write this in your own words"
        )
    return problems


def _quote_problems(entry: dict[str, Any], text: str) -> list[str]:
    problems: list[str] = []
    for claim in entry["claims"]["claims"]:
        locator = claim["locator"]
        quote, sha = locator.get("quote"), locator.get("sentence_sha256")
        if quote and not check_quote_grounding(quote, text):
            problems.append(f"{claim['claim_id']}: quote not found in the paper: {quote[:70]!r}")
        if sha and not check_closed_access_grounding(sha, locator.get("short_anchor"), text):
            problems.append(f"{claim['claim_id']}: no sentence in the paper matches sentence_sha256 {sha[:12]}... and its short_anchor")
    for disc in entry["claims"].get("discrepancies") or []:
        for statement in disc["statements"]:
            if statement.get("read_from_figure"):
                continue
            if "locator" in statement and not check_quote_grounding(statement["quote"], text):
                problems.append(f"discrepancy {disc['discrepancy_id']}: statement quote not found in the paper: {statement['quote'][:70]!r}")
    for model in entry["experiments"].get("models") or []:
        for disease in model["models_disease"]:
            if not check_quote_grounding(disease["quote"], text):
                problems.append(f"model {model['model_id']}: models_disease quote not found in the paper: {disease['quote'][:70]!r}")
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
) -> tuple[str | None, str, str | None, dict[str, str] | None, list[str]]:
    """(text, where it came from, why there is none, identifiers the article states, xml CC URLs)."""
    if text is not None:
        return text, "file", None, None, []
    paper = entry["paper"]
    if paper["access_status"] == CLOSED_ACCESS:
        return None, "none", f"the paper is {paper['access_status']}, so its text is not fetched; pass --text FILE", None, []
    if not fetch:
        return None, "none", "--no-fetch was given and there is no --text FILE", None, []
    pmcid = paper.get("pmcid")
    if not pmcid:
        return None, "none", "paper.yaml has no pmcid, so there is nothing to fetch; pass --text FILE", None, []
    try:
        if verify_licence:
            fetched, source, ids, cc_urls = fetch_open_access_bundle(pmcid)
            return fetched, source, None, ids, cc_urls
        fetched, source, ids = fetch_open_access_article(pmcid, default_cache_dir())
    except PaperTextError as exc:
        return None, "none", f"the text could not be fetched: {exc}", None, []
    return fetched, source, None, ids, []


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
    if allow_older_v02 and isinstance(entry.get("paper"), dict) and entry["paper"].get("schema_version") == "0.2":
        checked_entry = upgrade_v02_to_v03(entry)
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


def check_entry(
    entry_dir: Path,
    text_file: Path | None = None,
    fetch: bool = True,
    verify_licence: bool = False,
    *,
    allow_older_v02: bool = False,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "result": "refused", "errors": [], "marks": [], "reason": None,
        "counts": {"text": 0, "figure": 0, "both": 0}, "text_source": "none", "identity": "not checked: no text",
        "licence": "not checked", "statements_read_from_figure": 0,
    }

    def error(kind: str, message: str) -> None:
        out["errors"].append({"kind": kind, "message": message})

    given_text = None if text_file is None else _read_text_file(text_file)
    entry, file_problems = _load_entry(entry_dir)
    format_problems, entry = _format_problems(entry, file_problems, allow_older_v02=allow_older_v02)
    for problem in format_problems:
        error("FORMAT", problem)
    if format_problems:
        return out
    problems, out["counts"] = _structure_problems(entry["claims"]["claims"], entry["paper"]["access_status"])
    if entry["paper"]["access_status"] != OPEN_ACCESS:
        problems += _no_reuse_problems(entry)
    for problem in problems:
        error("QUOTE", problem)
    out["statements_read_from_figure"] = sum(
        bool(statement.get("read_from_figure"))
        for disc in entry["claims"].get("discrepancies") or [] for statement in disc["statements"]
    )
    text, out["text_source"], out["reason"], ids, xml_cc_urls = _get_text(
        entry, given_text, fetch, verify_licence=verify_licence,
    )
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
    out["marks"] = [{"claim_id": c, "mark": m, "sentence": s} for c, m, s in entry_marks(entry)]
    if out["errors"]:
        pass
    elif text is None:
        out["result"] = "not checked"
    else:
        out["result"] = "passed"
    return out


def print_sentence_locator(pmcid: str, text_file: Path | None) -> int:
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
    locator = sentence_locator(sentence, text)
    if locator is None:
        in_text = bool(normalize_text(sentence)) and normalize_text(sentence) in normalize_text(text)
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
    if out["result"] == "not checked":
        _say(f"RESULT: not checked: {out['reason']}")
    elif out["result"] == "refused":
        _say(f"RESULT: refused ({len(out['errors'])} problem(s))")
    else:
        _say(f"RESULT: passed (text from {out['text_source']}; paper identity {out['identity']})")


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
    args = parser.parse_args(argv)
    try:
        out = check_entry(args.entry_dir, args.text, fetch=not args.no_fetch, verify_licence=args.verify_licence)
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
