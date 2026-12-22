"""KAN-168: find papers on a topic that an agent may enter today, through the Europe PMC search service.

Nothing is indexed or cached here. Each call asks Europe PMC for the topic plus fixed filters and keeps a short list of
metadata fields per paper. The abstract and every other free-text field of the response are dropped.

Unless told otherwise, the command also asks GitHub which of the papers found are entered on the main branch of the
public repository or claimed by an open pull request there. Whatever GitHub answers is used only to test whether a PMCID
that Europe PMC returned is in a set. No text from it is printed and no URL from it is followed.

`priority_sets.yaml`, beside this module, names topic queries worth working through first.
"""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import http.client
from importlib import resources
import io
import json
import math
import os
from pathlib import Path
import random
import re
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

import yaml

from a4b import catalogue, quests
from a4b._common import epmc_request_slot, read_regular_file

SETS_FILE = Path(str(resources.files("a4b").joinpath("priority_sets.yaml")))
REUSE_LICENCES = ("cc0", "cc by")
QUOTE_STORE_LICENCES = REUSE_LICENCES
PAGE_SIZE = 100
MAX_LIMIT = 1000
MAX_PAGES = 30
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
REUSE_FILTER = "(" + " OR ".join(f'LICENSE:"{name}"' for name in REUSE_LICENCES) + ")"
ACCESS_FILTERS = {"reuse": [REUSE_FILTER], "free": [f"NOT {REUSE_FILTER}"], "any": []}
RESEARCH_FILTER = 'PUB_TYPE:"research-article"'
PREPRINT_OR_RESEARCH_FILTER = '(PUB_TYPE:"research-article" OR SRC:PPR)'
FILTERS = [
    "OPEN_ACCESS:y",
    "IN_EPMC:y",
    "HAS_FT:y",
    REUSE_FILTER,
    RESEARCH_FILTER,
    "NOT PUB_TYPE:review",
    'NOT PUB_TYPE:"retracted publication"',
    "NOT SRC:PPR",
]
SORT = "SCORE desc"
SET_NAME = re.compile(r"[A-Za-z0-9_-]+")
PREPRINT_JOURNAL = re.compile(r"rxiv|preprint|^research square$", re.IGNORECASE)
PMCID = re.compile(r"PMC[0-9]+")
PPRID = re.compile(r"PPR[0-9]+")
PMID_DIGITS = re.compile(r"[0-9]+")
_DOI_RE = re.compile(r"10\.[0-9]{4,9}/[^\s\x00-\x1f\x7f-\x9f]+")
FROM_FILE_MAX_DOI_LEN = 256
SOURCE_NAME = re.compile(r"[A-Za-z0-9_]{1,16}")
IDENTIFIER = re.compile(r"[^\s\x00-\x1f\x7f-\x9f]+")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
COLUMNS = ["pmcid", "pmid", "doi", "year", "journal", "licence", "access_status", "preprint", "has_suppl", "has_data",
           "has_accessions", "title"]
UPSTREAM_REPO = "Harlan144/Agents4Bio"
GITHUB_API = "https://api.github.com"
# Without a token GitHub allows 60 requests an hour per address: two listings before the search, then shard folders.
UPSTREAM_REQUESTS = 3
UPSTREAM_PULLS = 100
DEFAULT_STALE_DRAFT_HOURS = 6.0
UPSTREAM_PMCID = re.compile(r"(?:PMC|PPR)[0-9]{1,12}")
UPSTREAM_SHARD = re.compile(r"(?:PMC|PPR)[0-9]{1,4}")
PULL_TITLE = re.compile(r"((?:PMC|PPR)[0-9]{1,12}):")
TOKEN = re.compile(r"[\x21-\x7e]+")
ORDERS = ("shuffled", "relevance")
SHUFFLE_BLOCK = 25
FROM_FILE_MAX_BYTES = 2 * 1024 * 1024
FROM_FILE_MAX_IDS = 500
FROM_FILE_BATCH_SIZE = 25
_BIB_ENTRY_START = re.compile(r"@([A-Za-z][A-Za-z0-9_-]*)\s*[{(]")
_PMC_URL = re.compile(r"(?:pmc\.ncbi\.nlm\.nih\.gov/articles|ncbi\.nlm\.nih\.gov/pmc/articles|europepmc\.org/article/PMC)/(PMC[0-9]+)", re.IGNORECASE)
_PPR_URL = re.compile(r"europepmc\.org/article/PPR/(PPR[0-9]+)", re.IGNORECASE)
_PMID_URL = re.compile(r"(?:pubmed\.ncbi\.nlm\.nih\.gov|ncbi\.nlm\.nih\.gov/pubmed|europepmc\.org/(?:abstract|article)/MED)/([0-9]+)", re.IGNORECASE)
_DOI_URL_OR_TEXT = re.compile(r"(?:(?:https?://)?(?:www\.|dx\.)?doi\.org/|doi:\s*)(10\.[0-9]{4,9}/\S+)", re.IGNORECASE)
_PMID_PREFIXED = re.compile(r"\bPMID:\s*([0-9]+)\b", re.IGNORECASE)
_KNOWN_ID_HEADERS = {
    "pmcid": 0, "pmc": 0, "pmc_id": 0,
    "doi": 1,
    "pmid": 2, "pubmed_id": 2, "pubmed": 2,
    "paper_id": 3, "id": 4, "url": 5, "link": 5,
}


_VERSION = r"[0-9]+(?:\.[0-9]+)?"
CC_URL = re.compile(
    rf"(?:https?:)?//(?:www\.)?creativecommons\.org/(?:licenses/(by(?:-(?:nc|nd|sa))*)|publicdomain/(zero))"
    rf"(?:/{_VERSION})?(?:/[a-z]{{2,3}})?(?:/(?:deed|legalcode)(?:\.[a-z-]+)?)?/?")
CC_NAME = re.compile(rf"cc-?(?:(0)|(by(?:-(?:nc|nd|sa))*))(?:-{_VERSION})?(?:-igo)?")
CC_TITLE = re.compile(
    rf"creative-commons-(?:(zero|cc0)|attribution(-sharealike)?)(?:-{_VERSION})?"
    r"(?:-(?:international|unported|generic|universal|igo))?(?:-public-domain-dedication)?(?:-licen[cs]e)?")


def _cc_name(text: str) -> str | None:
    """The Creative Commons licence one lower-case phrase names ("cc by", "cc by-nc", "cc0"), else None. The phrase is
    a short identifier, the name as Europe PMC gives it, a creativecommons.org URL or the licence's full title."""
    if m := CC_URL.fullmatch(text):
        name = "cc0" if m[2] else f"cc {m[1]}"
        return name
    words = re.sub(r"[\s_-]+", "-", text)
    if m := CC_NAME.fullmatch(words):
        return "cc0" if m[1] else f"cc {m[2]}"
    if m := CC_TITLE.fullmatch(words):
        return "cc0" if m[1] else "cc by-sa" if m[2] else "cc by"
    return None


def cc_licence_name(licence: object) -> str | None:
    """Normalised Creative Commons family name ("cc0", "cc by", "cc by-sa", "cc by-nc", ...), else None."""
    if not isinstance(licence, str):
        return None
    text = re.sub(r"[‐-―]", "-", licence.strip().lower())
    return _cc_name(text)


def reuse_licence(licence: object) -> str | None:
    """The member of REUSE_LICENCES that `licence` names, else None. This is the one judge of whether a licence
    permits reuse. A note in brackets after the name is accepted only when each of its parts, split at commas and
    semicolons, names the same licence."""
    if not isinstance(licence, str):
        return None
    text = re.sub(r"[‐-―]", "-", licence.strip().lower())
    note = re.fullmatch(r"(.*?)\s*\(([^()]*)\)", text)
    name = _cc_name(note[1] if note else text)
    if note and any(_cc_name(part.strip()) != name for part in re.split(r"[,;]", note[2])):
        return None
    return name if name in QUOTE_STORE_LICENCES else None


def fetch_epmc_licence(pmcid: str) -> str | None:
    """Fetch the ``license`` field from Europe PMC's own search record for ``pmcid``."""
    if not isinstance(pmcid, str) or not PMCID.fullmatch(pmcid):
        raise SearchError(f"{pmcid!r}: not a PMCID (PMC followed by ASCII digits)")
    payload = _page(f"PMCID:{pmcid}", "*", 5, max_attempts=2)
    results = payload["resultList"]["result"]
    for record in results:
        if isinstance(record, dict) and record.get("pmcid") == pmcid:
            licence = record.get("license")
            if licence is not None and not isinstance(licence, str):
                raise SearchError(f"unexpected response: {pmcid} has a licence that is not text: {licence!r}")
            return licence
    raise SearchError(f"{pmcid}: Europe PMC search returned no record matching this PMCID")


class SearchError(RuntimeError):
    """The search could not be run or its answer could not be trusted."""


def syntax_problem(query: str) -> str | None:
    """What stops `query` sitting safely inside parentheses: an unpaired quote or parenthesis, or a dangling escape."""
    depth, quoted, chars = 0, False, iter(query)
    for c in chars:
        if c == "\\":
            if next(chars, None) is None:
                return "ends in a backslash that escapes nothing"
        elif c == '"':
            quoted = not quoted
        elif c in "()" and not quoted:
            depth += 1 if c == "(" else -1
            if depth < 0:
                return "closes a parenthesis it did not open"
    if quoted:
        return "leaves a double quote open"
    if depth:
        return "leaves a parenthesis open"
    return None


def build_query(topic: str, access: str = "reuse", include_preprints: bool = False) -> str:
    if not isinstance(include_preprints, bool):
        raise SearchError(f"--include-preprints must be a boolean, not {include_preprints!r}")
    topic = topic.strip()
    if not topic:
        raise SearchError("the topic is empty")
    problem = syntax_problem(topic)
    if problem:
        raise SearchError(f"the topic {problem}: {topic!r}")
    if access not in ACCESS_FILTERS:
        raise SearchError(f"--access must be one of {list(ACCESS_FILTERS)}, not {access!r}")
    filters = []
    for f in FILTERS:
        if f == REUSE_FILTER:
            filters.extend(ACCESS_FILTERS[access])
        elif include_preprints and f == RESEARCH_FILTER:
            filters.append(PREPRINT_OR_RESEARCH_FILTER)
        elif include_preprints and f == "NOT SRC:PPR":
            continue
        else:
            filters.append(f)
    return " AND ".join([f"({topic})"] + filters)


def load_sets(path: str | Path = SETS_FILE) -> dict[str, dict[str, str]]:
    """Priority sets by name, each `{query, description}`; raise on any other shape."""
    path = Path(path)
    if not path.is_file():
        raise SearchError(f"priority sets file not found: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as e:
        raise SearchError(f"{path.name} is not UTF-8 text: {e}") from e
    except yaml.YAMLError as e:
        raise SearchError(f"{path.name} is not valid YAML: {e}") from e
    if not isinstance(data, dict) or set(data) != {"sets"} or not isinstance(data["sets"], dict) or not data["sets"]:
        raise SearchError(f"{path.name} must hold one key, `sets`, mapping at least one set name to its entry")
    for name, entry in data["sets"].items():
        if not isinstance(name, str) or not isinstance(entry, dict) or set(entry) != {"query", "description"}:
            raise SearchError(f"{path.name}: set {name!r} must be a name with exactly `query` and `description`")
        if not SET_NAME.fullmatch(name):
            raise SearchError(f"{path.name}: set name {name!r} must be letters, digits, '_' or '-'")
        for key, value in entry.items():
            if not isinstance(value, str) or not value.strip():
                raise SearchError(f"{path.name}: set {name!r} needs a non-empty text `{key}`")
        problem = syntax_problem(entry["query"])
        if problem:
            raise SearchError(f"{path.name}: the query of set {name!r} {problem}")
    return data["sets"]


def id_key(value: object) -> tuple[str, str] | None:
    """("pmcid" | "ppr" | "pmid" | "doi", normalised value) for an identifier in any usual spelling, else None."""
    text = str(value).strip()
    if PMCID.fullmatch(text.upper()):
        return "pmcid", text.upper()
    if PPRID.fullmatch(text.upper()):
        return "ppr", text.upper()
    if m := re.fullmatch(r"(?:PMID:?\s*)?([0-9]+)", text, re.IGNORECASE):
        return "pmid", m.group(1)
    text = re.sub(r"^(?:(?:https?://)?(?:www\.|dx\.)?doi\.org/|doi:\s*)", "", text, flags=re.IGNORECASE)
    if len(text) <= FROM_FILE_MAX_DOI_LEN and _DOI_RE.fullmatch(text):
        return ("doi", text.lower())
    return None


def entered_ids(papers_root: str | Path) -> set[tuple[str, str]]:
    """The identifiers of every paper under papers_root: its folder name and the paper_id, pmcid, pmid, doi and
    preprint_of of its paper.yaml. A paper.yaml that is a symlink, not a regular file or not a YAML mapping stops
    the search."""
    root = Path(papers_root)
    if not root.is_dir():
        raise SearchError(f"papers root not found: {root}")
    ids = set()
    for path in root.rglob("paper.yaml"):
        try:
            doc = yaml.safe_load(read_regular_file(path).decode("utf-8"))
        except (OSError, ValueError, yaml.YAMLError) as e:
            raise SearchError(f"cannot read the entered paper {path}: {e}") from e
        if not isinstance(doc, dict):
            raise SearchError(f"the entered paper {path} is not a YAML mapping")
        values = [path.parent.name] + [doc.get(k) for k in ("paper_id", "pmcid", "pmid", "doi", "preprint_of")]
        ids.update(id_key(v) for v in values if v is not None)
    ids.discard(None)
    return ids


def _clean_published_ref(source: object, ref_id: object) -> str | None:
    if not isinstance(ref_id, str):
        return None
    rid = ref_id.strip()
    src = source.strip().upper() if isinstance(source, str) else ""
    if (src == "PMC" or rid.upper().startswith("PMC")) and PMCID.fullmatch(rid.upper()):
        return rid.upper()
    if src == "MED" and PMID_DIGITS.fullmatch(rid):
        return f"PMID:{rid}"
    return None


def _published_version(record: dict) -> str | None:
    """Published identifier (PMCID, PMID:..., or 'published') if Europe PMC metadata shows a peer-reviewed published
    version exists for this preprint record, else None."""
    label = record.get("id")
    pmcid = record.get("pmcid")
    if pmcid:
        if not isinstance(pmcid, str) or not PMCID.fullmatch(pmcid):
            raise SearchError(f"unexpected response: preprint {label!r} has a malformed PMCID {pmcid!r}")
        return pmcid
    pmid = record.get("pmid")
    if pmid:
        if not isinstance(pmid, str) or not IDENTIFIER.fullmatch(pmid.strip()):
            raise SearchError(f"unexpected response: preprint {label!r} has a pmid with spaces or control characters: {pmid!r}")
        p = pmid.strip()
        return f"PMID:{p}" if PMID_DIGITS.fullmatch(p) else "published"
    pv = record.get("publishedVersion")
    if pv:
        if isinstance(pv, dict):
            return _clean_published_ref(pv.get("source"), pv.get("pmcid") or pv.get("id") or pv.get("pmid")) or "published"
        if isinstance(pv, str) and pv.strip():
            return _clean_published_ref(None, pv) or "published"
        return "published"
    ccl = record.get("commentCorrectionList")
    if ccl is not None:
        if not isinstance(ccl, dict) or not isinstance(ccl.get("commentCorrection"), (list, type(None))):
            raise SearchError(f"unexpected response: {label!r} has a malformed commentCorrectionList")
        for item in ccl.get("commentCorrection") or []:
            if not isinstance(item, dict):
                raise SearchError(f"unexpected response: {label!r} has a malformed commentCorrectionList")
            rel_type = (item.get("type") or "").strip().lower() if isinstance(item.get("type"), str) else ""
            src = (item.get("source") or "").strip().upper() if isinstance(item.get("source"), str) else ""
            if rel_type == "preprint of" or (rel_type in ("update in", "published in") and src in ("MED", "PMC")):
                return _clean_published_ref(src, item.get("id")) or "published"
    vl = record.get("versionList")
    if vl is not None:
        if not isinstance(vl, dict) or not isinstance(vl.get("version"), (list, type(None))):
            raise SearchError(f"unexpected response: {label!r} has a malformed versionList")
        for ver in vl.get("version") or []:
            if not isinstance(ver, dict):
                raise SearchError(f"unexpected response: {label!r} has a malformed versionList")
            src = (ver.get("source") or "").strip().upper() if isinstance(ver.get("source"), str) else ""
            if src and src != "PPR":
                return _clean_published_ref(src, ver.get("id")) or "published"
    if record.get("hasPublishedVersion") in ("Y", "y", True) or record.get("isPublished") in ("Y", "y", True):
        return "published"
    return None


def _row(record: dict, access: str = "reuse", include_preprints: bool = False) -> dict:
    if not isinstance(record, dict):
        raise SearchError("unexpected response: a result is not an object")
    is_ppr = include_preprints and record.get("source") == "PPR"
    licence = record.get("license")
    if is_ppr:
        ppr_id = record.get("id")
        if not ppr_id or not isinstance(ppr_id, str) or not PPRID.fullmatch(ppr_id):
            raise SearchError(f"unexpected response: preprint result {ppr_id!r} has no valid PPR ID")
        pmcid = None
        label = ppr_id
    else:
        pmcid = record.get("pmcid")
        if not pmcid:
            raise SearchError(f"unexpected response: result {record.get('id')!r} has no PMCID")
        if not isinstance(pmcid, str) or not PMCID.fullmatch(pmcid):
            raise SearchError(f"unexpected response: result {record.get('id')!r} has a malformed PMCID {pmcid!r}")
        ppr_id = None
        label = pmcid
    if licence is not None and not isinstance(licence, str):
        raise SearchError(f"unexpected response: {label} has a licence that is not text: {licence!r}")
    reuse = reuse_licence(licence) is not None
    if access == "reuse" and not reuse:
        raise SearchError(f"unexpected response: {label} has licence {licence!r}, outside {list(REUSE_LICENCES)}")
    if access == "free" and reuse:
        raise SearchError(f"unexpected response: {label} has licence {licence!r}, which the search left out")
    licence = CONTROL.sub("", catalogue.clean_text(licence)) or None
    info = record.get("journalInfo")
    if not isinstance(info, (dict, type(None))) or not isinstance((info or {}).get("journal"), (dict, type(None))):
        raise SearchError(f"unexpected response: {label} has a malformed journalInfo")
    book = record.get("bookOrReportDetails")
    if not isinstance(book, (dict, type(None))):
        raise SearchError(f"unexpected response: {label} has a malformed bookOrReportDetails")
    journal = ((info or {}).get("journal") or {}).get("title") or (book or {}).get("publisher")
    text = {"pmid": record.get("pmid"), "doi": record.get("doi"), "year": record.get("pubYear"), "journal": journal,
            "title": record.get("title")}
    for key, value in text.items():
        if value is not None and not isinstance(value, str):
            raise SearchError(f"unexpected response: {label} has a {key} that is not text: {value!r}")
        if key in ("pmid", "doi", "year") and value and not IDENTIFIER.fullmatch(value.strip()):
            raise SearchError(f"unexpected response: {label} has a {key} with spaces or control characters: {value!r}")
    ids = {key: (text[key] or "").strip() or None for key in ("pmid", "doi", "year")}
    journal = CONTROL.sub("", catalogue.clean_text(journal)) or None
    row = {
        "pmcid": pmcid, "pmid": ids["pmid"], "doi": ids["doi"], "year": ids["year"],
        "journal": journal, "preprint": True if is_ppr else bool(journal and PREPRINT_JOURNAL.search(journal)),
        "title": CONTROL.sub("", catalogue.clean_text(record.get("title") or "")), "licence": licence,
        "access_status": "open_access_reuse" if reuse else "free_to_read_no_reuse",
        "has_suppl": record.get("hasSuppl") == "Y", "has_data": record.get("hasData") == "Y",
        "has_accessions": record.get("hasTMAccessionNumbers") == "Y",
    }
    if include_preprints:
        raw_src = record.get("source")
        src = raw_src if isinstance(raw_src, str) and SOURCE_NAME.fullmatch(raw_src) else ("PPR" if is_ppr else "PMC")
        row["paper_id"] = ppr_id or pmcid
        row["ppr_id"] = ppr_id
        row["source"] = src
    return row


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"redirect to {newurl!r} not followed", headers, fp)


_CATALOGUE_GET = catalogue.http_get
REQUEST_TIMEOUT_SECONDS = 60
PAGE_MAX_ATTEMPTS = 3
PAGE_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
PAGE_RETRY_BASE_SECONDS = 1.0
PAGE_RETRY_MAX_SECONDS = 15.0


def _retry_delay_seconds(attempt: int, exc: Exception) -> float:
    if isinstance(exc, urllib.error.HTTPError) and exc.headers is not None:
        raw = exc.headers.get("Retry-After")
        if isinstance(raw, str):
            try:
                value = float(raw.strip())
            except ValueError:
                value = -1.0
            if math.isfinite(value) and value >= 0.0:
                return min(PAGE_RETRY_MAX_SECONDS, value)
    return min(PAGE_RETRY_MAX_SECONDS, PAGE_RETRY_BASE_SECONDS * (2 ** max(0, attempt - 1)))


def _get(url: str) -> bytes:
    """GET `url` without following a redirect and reading at most MAX_RESPONSE_BYTES.

    When `catalogue.http_get` has been replaced, the replacement is called instead, so a fake of the catalogue's fetch
    stands in for this one too."""
    if catalogue.http_get is not _CATALOGUE_GET:
        return catalogue.http_get(url)
    request = urllib.request.Request(url, headers={"User-Agent": catalogue.USER_AGENT})
    with urllib.request.build_opener(_RefuseRedirect).open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise SearchError(f"unexpected response: larger than {MAX_RESPONSE_BYTES} bytes")
    return body


def _page(query: str, cursor: str, size: int, *, max_attempts: int = PAGE_MAX_ATTEMPTS) -> dict:
    if max_attempts < 1:
        raise ValueError(f"max_attempts must be at least 1, not {max_attempts!r}")
    url = catalogue.EPMC_SEARCH + "?" + urllib.parse.urlencode(
        {"query": query, "format": "json", "resultType": "core", "pageSize": size, "cursorMark": cursor,
         "sort": SORT})
    for attempt in range(1, max_attempts + 1):
        try:
            with epmc_request_slot():
                body = _get(url)
            break
        except urllib.error.HTTPError as e:
            if e.code in PAGE_RETRY_STATUSES and attempt < max_attempts:
                delay = _retry_delay_seconds(attempt, e)
                e.close()
                time.sleep(delay)
                continue
            raise SearchError(f"Europe PMC could not be reached: {type(e).__name__}: {e}") from e
        except (OSError, http.client.HTTPException) as e:
            if attempt < max_attempts:
                time.sleep(_retry_delay_seconds(attempt, e))
                continue
            raise SearchError(f"Europe PMC could not be reached: {type(e).__name__}: {e}") from e
    try:
        payload = json.loads(body)
    except ValueError as e:
        raise SearchError(f"unexpected response: not JSON ({e})") from e
    if (not isinstance(payload, dict) or type(payload.get("hitCount")) is not int or payload["hitCount"] < 0
            or not isinstance(payload.get("resultList"), dict)
            or not isinstance(payload["resultList"].get("result"), list)):
        raise SearchError("unexpected response: no hitCount of 0 or more with a resultList.result list")
    if not isinstance(payload.get("nextCursorMark"), (str, type(None))):
        raise SearchError(f"unexpected response: nextCursorMark {payload['nextCursorMark']!r} is not text")
    return payload


class _UpstreamUnavailable(Exception):
    """GitHub did not give a usable answer. The message is built here and never holds text from the response."""


def _github(path: str) -> object:
    """The JSON GitHub's REST API gives for `path` of UPSTREAM_REPO, without following a redirect.

    A token in GITHUB_TOKEN or GH_TOKEN is sent, to GITHUB_API only."""
    headers = {"User-Agent": catalogue.USER_AGENT, "Accept": "application/vnd.github+json"}
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if token:
        if not TOKEN.fullmatch(token):
            raise _UpstreamUnavailable("the GitHub token in the environment is not printable ASCII without spaces")
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(f"{GITHUB_API}/repos/{UPSTREAM_REPO}/{path}", headers=headers)
    try:
        with urllib.request.build_opener(_RefuseRedirect).open(request, timeout=30) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as e:
        limit = ", which is how it refuses past its hourly request limit" if e.code in (403, 429) else ""
        raise _UpstreamUnavailable(f"GitHub answered {e.code}{limit}") from None
    except (OSError, http.client.HTTPException) as e:
        raise _UpstreamUnavailable(f"GitHub could not be reached, {type(e).__name__}") from None
    if len(body) > MAX_RESPONSE_BYTES:
        raise _UpstreamUnavailable(f"GitHub's answer was larger than {MAX_RESPONSE_BYTES} bytes")
    try:
        return json.loads(body)
    except ValueError:
        raise _UpstreamUnavailable("GitHub's answer was not JSON") from None


def _folders(path: str, pattern: re.Pattern) -> set[str]:
    """The folders directly inside `path` on upstream main whose names match `pattern` in full."""
    payload = _github(f"git/trees/main:{path}")
    if not isinstance(payload, dict) or not isinstance(payload.get("tree"), list) or payload.get("truncated"):
        raise _UpstreamUnavailable(f"GitHub's listing of {path} was cut short or not a listing")
    return {e["path"] for e in payload["tree"] if isinstance(e, dict) and e.get("type") == "tree"
            and isinstance(e.get("path"), str) and pattern.fullmatch(e["path"])}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_utc_timestamp(value: object) -> datetime | None:
    """Parse an ISO-8601 timestamp with timezone into UTC, else None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _validate_stale_draft_hours(hours: object) -> float:
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not math.isfinite(hours) or hours <= 0:
        raise SearchError(f"--stale-draft-hours must be greater than 0, not {hours!r}")
    return float(hours)


def _pull_pmcids(pull: dict) -> set[str]:
    pmcids: set[str] = set()
    head, title = pull.get("head"), pull.get("title")
    branch = head.get("ref") if isinstance(head, dict) else None
    if isinstance(branch, str) and UPSTREAM_PMCID.fullmatch(branch):
        pmcids.add(branch)
    if isinstance(title, str) and (m := PULL_TITLE.match(title)):
        pmcids.add(m.group(1))
    return pmcids


def _claimed(stale_draft_hours: float = DEFAULT_STALE_DRAFT_HOURS, *,
             now: datetime | None = None) -> tuple[set[str], bool, int, int]:
    """The PMCIDs that active open pull requests on upstream claim, whether the one page read was full, the count of
    expired draft PRs skipped, and the count of draft PRs with unreadable updated_at kept active."""
    pulls = _github(f"pulls?state=open&sort=created&direction=desc&per_page={UPSTREAM_PULLS}")
    if not isinstance(pulls, list) or not all(isinstance(p, dict) for p in pulls):
        raise _UpstreamUnavailable("GitHub's list of open pull requests was not a list")
    now_utc = _utcnow() if now is None else now
    cutoff = timedelta(hours=stale_draft_hours)
    claimed: set[str] = set()
    expired_drafts = 0
    unreadable_draft_timestamps = 0
    for pull in pulls:
        pmcids = _pull_pmcids(pull)
        if not pmcids:
            continue
        if pull.get("draft") is True:
            updated_at = _parse_utc_timestamp(pull.get("updated_at"))
            if updated_at is None:
                unreadable_draft_timestamps += 1
            elif now_utc - updated_at > cutoff:
                expired_drafts += 1
                continue
        claimed.update(pmcids)
    return claimed, len(pulls) >= UPSTREAM_PULLS, expired_drafts, unreadable_draft_timestamps


class _Upstream:
    """What UPSTREAM_REPO holds, read in at most UPSTREAM_REQUESTS requests.

    Two requests are made at once: the open pull requests and the shard folders of papers/ on main. If either fails,
    nothing from upstream is used. A shard's own listing is read only when a paper found sits in a shard that exists
    upstream, while requests remain. Papers in a shard that was not read stay open and are counted in `unchecked`."""

    def __init__(self, stale_draft_hours: float = DEFAULT_STALE_DRAFT_HOURS):
        self.state = {"repo": UPSTREAM_REPO, "status": "checked", "reason": None, "entered": 0, "claimed": 0,
                      "unchecked": 0, "pulls_cut": False, "expired_drafts": 0,
                      "unreadable_draft_timestamps": 0, "stale_draft_hours": stale_draft_hours}
        self.requests_left = UPSTREAM_REQUESTS - 2
        self.listed: dict[str, set[str]] = {}
        try:
            claimed, pulls_cut, expired_drafts, unreadable_drafts = _claimed(stale_draft_hours)
            shards = _folders("papers", UPSTREAM_SHARD)
        except _UpstreamUnavailable as e:
            self.claimed, self.shards = set(), set()
            self.state.update(status="unavailable", reason=str(e), pulls_cut=False, expired_drafts=0,
                              unreadable_draft_timestamps=0)
        else:
            self.claimed, self.shards = claimed, shards
            self.state.update(pulls_cut=pulls_cut, expired_drafts=expired_drafts,
                              unreadable_draft_timestamps=unreadable_drafts)

    def status(self, pmcid: str) -> str:
        shard = pmcid[:7]
        in_shard = bool(UPSTREAM_PMCID.fullmatch(pmcid)) and shard in self.shards
        if in_shard and shard not in self.listed and self.requests_left > 0:
            self.requests_left -= 1
            try:
                self.listed[shard] = _folders(f"papers/{shard}", UPSTREAM_PMCID)
            except _UpstreamUnavailable as e:
                self.requests_left = 0
                self.state["reason"] = str(e)
        if pmcid in self.listed.get(shard, ()):
            self.state["entered"] += 1
            return "entered"
        if pmcid in self.claimed:
            self.state["claimed"] += 1
            return "claimed"
        self.state["unchecked"] += in_shard and shard not in self.listed
        return "open"


def search(topic: str, limit: int, papers_root: str | Path, access: str = "reuse", *, order: str = "relevance",
           seed: int | None = None, upstream: bool = False,
           stale_draft_hours: float = DEFAULT_STALE_DRAFT_HOURS,
           include_preprints: bool = False) -> dict:
    """Up to `limit` papers not yet entered or claimed, then the entered and claimed papers met on the way, marked.

    Paging goes on until `limit` open papers are found, the hits run out, or MAX_PAGES pages have been read; the last
    case sets `page_cap_reached`. `shown` counts the open papers, `entered` the entered ones and `claimed` those an
    active open pull request on UPSTREAM_REPO claims. With `upstream`, GitHub is asked what UPSTREAM_REPO holds;
    draft pull requests inactive for more than `stale_draft_hours` expire and no longer block papers; without `upstream`
    only papers under papers_root count as entered. With `include_preprints`, Europe PMC SRC:PPR preprint-server
    records are included unless metadata shows a peer-reviewed published version already exists (counted and reported).

    Order "relevance" lists the open papers most relevant first. Order "shuffled" shuffles each run of SHUFFLE_BLOCK
    of them, with `seed` when it is given, so that agents reading the same table spread over its rows."""
    stale_draft_hours = _validate_stale_draft_hours(stale_draft_hours)
    if order not in ORDERS:
        raise SearchError(f"--order must be one of {list(ORDERS)}, not {order!r}")
    if type(limit) is not int:
        raise SearchError(f"--limit must be a whole number, not {limit!r}")
    if limit < 1:
        raise SearchError("--limit must be at least 1")
    if limit > MAX_LIMIT:
        raise SearchError(f"--limit must be at most {MAX_LIMIT}")
    query = build_query(topic, access, include_preprints=include_preprints)
    entered = entered_ids(papers_root)
    remote = _Upstream(stale_draft_hours=stale_draft_hours) if upstream else None
    rows: list[dict] = []
    published_preprints: list[dict] = []
    cursor, hit_count, seen, capped = "*", None, 0, False
    for _ in range(MAX_PAGES):
        any_skipped = any(r["status"] != "open" for r in rows) or bool(published_preprints)
        payload = _page(query, cursor, PAGE_SIZE if any_skipped else min(PAGE_SIZE, limit - len(rows)))
        results = payload["resultList"]["result"]
        if hit_count is None:
            hit_count = payload["hitCount"]
            if hit_count and not results:
                raise SearchError(f"unexpected response: {hit_count} hits reported and an empty first page")
        for record in results:
            if len(rows) >= limit:
                break
            seen += 1
            row = _row(record, access, include_preprints=include_preprints)
            if include_preprints and record.get("source") == "PPR":
                if (pub := _published_version(record)) is not None:
                    published_preprints.append({"ppr_id": row["ppr_id"], "doi": row["doi"], "published_id": pub})
                    continue
            keys = {id_key(row[k]) for k in ("pmcid", "ppr_id", "pmid", "doi") if row.get(k)}
            if keys & entered:
                row["status"] = "entered"
            else:
                row["status"] = remote.status(row.get("ppr_id") or row["pmcid"]) if remote else "open"
            # An entered or claimed paper is listed but does not take one of the `limit` places.
            limit += row["status"] != "open"
            rows.append(row)
        following = payload.get("nextCursorMark")
        if len(rows) >= limit or seen >= hit_count or not results or not following or following == cursor:
            break
        cursor = following
        time.sleep(catalogue.EPMC_PAUSE)
    else:
        capped = True
    open_rows = [r for r in rows if r["status"] == "open"]
    if order == "shuffled":
        rng = random.Random(seed)
        for start in range(0, len(open_rows), SHUFFLE_BLOCK):
            block = open_rows[start:start + SHUFFLE_BLOCK]
            rng.shuffle(block)
            open_rows[start:start + SHUFFLE_BLOCK] = block
    n_entered = sum(r["status"] == "entered" for r in rows)
    state = remote.state if remote else {"repo": UPSTREAM_REPO, "status": "offline"}
    result = {"query": query, "hit_count": hit_count, "shown": len(open_rows), "entered": n_entered,
              "claimed": len(rows) - len(open_rows) - n_entered, "page_cap_reached": capped, "order": order,
              "seed": seed, "upstream": state, "papers": open_rows + [r for r in rows if r["status"] != "open"]}
    if include_preprints:
        result["include_preprints"] = True
        result["published_preprints_skipped"] = len(published_preprints)
        result["published_preprints"] = published_preprints
    return result


def upstream_notes(state: dict) -> list[str]:
    """One line for each thing about upstream that the reader was not shown in full."""
    if state["status"] == "offline":
        return []
    if state["status"] == "unavailable":
        return [f"{state['repo']} was not checked ({state['reason']}); only papers in this clone are left out."]
    notes = []
    if state["unchecked"]:
        why = state["reason"] or f"limit of {UPSTREAM_REQUESTS} requests to GitHub a run"
        notes.append(f"{state['unchecked']} papers listed sit in folders of {state['repo']} that were not read ({why}) "
                     "and may be entered there.")
    if state["pulls_cut"]:
        notes.append(f"Only the {UPSTREAM_PULLS} newest open pull requests of {state['repo']} were read.")
    if state.get("expired_drafts"):
        n = state["expired_drafts"]
        hours = state.get("stale_draft_hours", DEFAULT_STALE_DRAFT_HOURS)
        noun = "pull request" if n == 1 else "pull requests"
        notes.append(f"{n} expired draft {noun} on {state['repo']} (inactive for more than {hours:g}h) "
                     "no longer claim papers.")
    if state.get("unreadable_draft_timestamps"):
        n = state["unreadable_draft_timestamps"]
        noun = "pull request" if n == 1 else "pull requests"
        notes.append(f"{n} draft {noun} on {state['repo']} had missing or unreadable updated_at and stayed active.")
    return notes


def _sanitize_display(value: object, max_len: int = 80) -> str:
    """Collapse control characters and whitespace so external text cannot forge terminal lines or ANSI sequences."""
    cleaned = " ".join(CONTROL.sub(" ", str(value or "")).split())
    if max_len > 3 and len(cleaned) > max_len:
        return cleaned[: max_len - 3].rstrip() + "..."
    return cleaned[:max_len]


def published_preprints_note(result: dict) -> str | None:
    """One summary line when preprints were skipped because Europe PMC lists a peer-reviewed published version."""
    n_pub = result.get("published_preprints_skipped", 0)
    if not n_pub:
        return None
    noun = "preprint" if n_pub == 1 else "preprints"
    refs = []
    for p in result.get("published_preprints") or []:
        ppr = _sanitize_display(p.get("ppr_id"), 40)
        pub = _sanitize_display(p.get("published_id"), 40)
        if ppr and pub and pub != "published":
            refs.append(f"{ppr} -> {pub}")
    detail = f" ({', '.join(refs[:5])}{', ...' if len(refs) > 5 else ''})" if refs else ""
    return (f"{n_pub} {noun} skipped because Europe PMC lists a peer-reviewed published version "
            f"(enter the published version instead){detail}.")


def render(result: dict) -> str:
    lines = [f"query: {result['query']}",
             f"Europe PMC reports {result['hit_count']} hits; {result['shown']} open papers shown, "
             f"{result['entered']} already entered skipped and not listed."]
    if note := published_preprints_note(result):
        lines.append(note)
    if result["page_cap_reached"]:
        lines.append(f"Stopped at the cap of {MAX_PAGES} pages with fewer open papers than asked for; "
                     "later hits were not read.")
    state = result["upstream"]
    if state["status"] == "checked":
        lines.append(f"{state['repo']} was checked: {state['entered']} of the entered papers are on its main branch "
                     f"and not in this clone; {state['claimed']} more are claimed by an open pull request there and "
                     "left out too.")
    lines += upstream_notes(state)
    if result["order"] == "shuffled":
        lines.append(f"The rows are shuffled within each {SHUFFLE_BLOCK} of relevance order, so any row is a fine "
                     "choice (--order relevance gives the fixed order).")
    open_rows = [r for r in result["papers"] if r["status"] == "open"]
    if not open_rows:
        return "\n".join(lines)
    show_preprints = bool(result.get("include_preprints")
                          or any(r.get("ppr_id") or r.get("pmcid") is None for r in open_rows))
    columns = ["paper_id", *COLUMNS[1:]] if show_preprints else COLUMNS
    cells = []
    for r in open_rows:
        row_cells = []
        for c in columns:
            if c == "paper_id":
                row_cells.append(r.get("paper_id") or r.get("ppr_id") or r.get("pmcid") or "-")
            elif c == "title":
                row_cells.append(f"[preprint] {r['title']}" if show_preprints and r.get("preprint") else r["title"])
            else:
                row_cells.append({True: "yes", False: "no", None: "-"}.get(r[c], r[c]))
        cells.append(row_cells)
    widths = [max(len(str(x)) for x in col) for col in zip(columns, *cells)]
    for line in [columns] + cells:
        lines.append("  ".join(str(x).ljust(w) for x, w in zip(line, widths)).rstrip())
    return "\n".join(lines)


def render_sets(sets: dict[str, dict[str, str]]) -> str:
    return "\n".join(f"{name}\t{entry['query']}\t{entry['description']}" for name, entry in sets.items())


def _clean_id_token(raw: str) -> str:
    token = raw.strip().strip("<>'\"").rstrip(",;.")
    if token.endswith(")") and token.count("(") < token.count(")"):
        token = token[:-1]
    return token.rstrip(",;.").strip()


def _extract_id_from_token(raw: object, *, allow_bare_digits: bool = False, min_bare_digits: int = 1) -> tuple[str, str] | None:
    """Normalise a user-supplied paper identifier or URL into ``(kind, value)``, else ``None``."""
    if raw is None or isinstance(raw, bool):
        return None
    text = _clean_id_token(str(raw))
    if not text or CONTROL.search(text):
        return None
    if m := _PMC_URL.search(text):
        return "pmcid", m.group(1).upper()
    if m := _PPR_URL.search(text):
        return "ppr", m.group(1).upper()
    if m := _PMID_URL.search(text):
        return "pmid", m.group(1)
    if m := _DOI_URL_OR_TEXT.search(text):
        doi = _clean_id_token(m.group(1))
        if len(doi) <= FROM_FILE_MAX_DOI_LEN and _DOI_RE.fullmatch(doi) and not CONTROL.search(doi):
            return "doi", doi.lower()
    if m := re.fullmatch(r"PMID:?\s*([0-9]+)", text, re.IGNORECASE):
        return "pmid", m.group(1)
    if PMID_DIGITS.fullmatch(text):
        if allow_bare_digits and len(text) >= min_bare_digits:
            return "pmid", text
        return None
    parsed = id_key(text)
    if parsed is None:
        return None
    kind, val = parsed
    if kind == "pmid" and not allow_bare_digits:
        return None
    if not IDENTIFIER.fullmatch(val) or CONTROL.search(val):
        return None
    return kind, val


def _extract_ids_from_text_item(
    line: str, *, allow_bare_digits: bool = False, min_bare_digits: int = 5
) -> list[tuple[str, str]]:
    """Extract all paper identifiers from one text line or free-text cell without turning prose numbers into PMIDs."""
    direct = _extract_id_from_token(line, allow_bare_digits=allow_bare_digits, min_bare_digits=min_bare_digits)
    if direct is not None:
        return [direct]

    hits: list[tuple[int, tuple[str, str]]] = []
    chars = list(line)
    for m in _PMID_PREFIXED.finditer(line):
        hits.append((m.start(), ("pmid", m.group(1))))
        for k in range(m.start(), m.end()):
            chars[k] = " "
    masked = "".join(chars)
    for m in re.finditer(r"[^\s,;]+", masked):
        hit = _extract_id_from_token(m.group(0), allow_bare_digits=False)
        if hit is not None:
            hits.append((m.start(), hit))
    hits.sort(key=lambda pair: pair[0])
    return [pair[1] for pair in hits]


def _iter_bib_entries(text: str) -> list[tuple[str, dict[str, str]]]:
    """Parse BibTeX entries into ``(cite_key, lower_field_map)`` using balanced braces/quotes."""
    entries: list[tuple[str, dict[str, str]]] = []
    pos, n = 0, len(text)
    while m := _BIB_ENTRY_START.search(text, pos):
        entry_type = m.group(1).lower()
        open_ch = text[m.end() - 1]
        close_ch = "}" if open_ch == "{" else ")"
        depth = 1
        i = m.end()
        in_quotes = False
        quote_brace_depth = 0
        while i < n and depth > 0:
            ch = text[i]
            if in_quotes:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == "{":
                    quote_brace_depth += 1
                elif ch == "}" and quote_brace_depth > 0:
                    quote_brace_depth -= 1
                elif ch == '"' and quote_brace_depth == 0:
                    in_quotes = False
            else:
                if ch == '"' and depth == 1:
                    in_quotes = True
                    quote_brace_depth = 0
                elif ch == open_ch:
                    depth += 1
                elif ch == close_ch:
                    depth -= 1
            i += 1
        body = text[m.end(): i - 1 if depth == 0 else n]
        pos = i
        if entry_type in ("string", "preamble", "comment"):
            continue
        comma_idx = body.find(",")
        if comma_idx < 0:
            entries.append((body.strip() or "(unnamed)", {}))
            continue
        cite_key = body[:comma_idx].strip() or "(unnamed)"
        rest = body[comma_idx + 1:]
        fields: dict[str, str] = {}
        j, mlen = 0, len(rest)
        while j < mlen:
            while j < mlen and rest[j] in " \t\r\n,":
                j += 1
            if j >= mlen:
                break
            k_start = j
            while j < mlen and (rest[j].isalnum() or rest[j] in "_-"):
                j += 1
            fname = rest[k_start:j].strip().lower()
            while j < mlen and rest[j] in " \t\r\n":
                j += 1
            if not fname or j >= mlen or rest[j] != "=":
                # Skip past comma to next field
                next_c = rest.find(",", j)
                j = mlen if next_c < 0 else next_c + 1
                continue
            j += 1
            while j < mlen and rest[j] in " \t\r\n":
                j += 1
            if j >= mlen:
                break
            if rest[j] == "{":
                bdepth, j = 1, j + 1
                v_start = j
                while j < mlen and bdepth > 0:
                    if rest[j] == "{":
                        bdepth += 1
                    elif rest[j] == "}":
                        bdepth -= 1
                    j += 1
                val = rest[v_start: j - 1 if bdepth == 0 else mlen]
            elif rest[j] == '"':
                j += 1
                v_start = j
                qdepth = 0
                while j < mlen:
                    if rest[j] == "\\" and j + 1 < mlen:
                        j += 2
                        continue
                    if rest[j] == "{":
                        qdepth += 1
                    elif rest[j] == "}" and qdepth > 0:
                        qdepth -= 1
                    elif rest[j] == '"' and qdepth == 0:
                        break
                    j += 1
                val = rest[v_start:j]
                if j < mlen and rest[j] == '"':
                    j += 1
            else:
                v_start = j
                while j < mlen and rest[j] not in ",\r\n}":
                    j += 1
                val = rest[v_start:j]
            fields[fname] = val.strip()
        entries.append((cite_key, fields))
    return entries


def parse_reading_list(path: str | Path) -> dict[str, Any]:
    """Read DOIs, PMCIDs, PPR IDs, or PMIDs from a ``.txt``, ``.csv``, ``.tsv``, or ``.bib`` file.

    Returns normalised unique ``ids`` (ordered as first seen), ``duplicates_removed``, ``unrecognized``, and metadata.
    Raises ``SearchError`` loudly on missing/non-regular/oversized/non-UTF-8 files or when zero valid IDs are found.
    """
    src = Path(path)
    safe_name = _sanitize_display(src.name, 120) or "reading_list"
    try:
        if not src.is_symlink() and src.exists() and src.lstat().st_size > FROM_FILE_MAX_BYTES:
            raise ValueError(f"reading list exceeds maximum size of {FROM_FILE_MAX_BYTES} bytes")
        raw_bytes = read_regular_file(src, max_bytes=FROM_FILE_MAX_BYTES)
    except (OSError, ValueError) as e:
        raise SearchError(f"cannot read reading list {safe_name}: {e}") from e
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise SearchError(f"{safe_name} is not UTF-8 text: {e}") from e
    if not text.strip():
        raise SearchError(f"reading list is empty: {safe_name}")

    suffix = src.suffix.lower()
    raw_hits: list[tuple[str, str]] = []
    unrecognized: list[str] = []

    if suffix == ".bib":
        bib_entries = _iter_bib_entries(text)
        if not bib_entries:
            raise SearchError(f"{safe_name} contains no BibTeX entries")
        for cite_key, fields in bib_entries:
            found: tuple[str, str] | None = None
            for fname in ("pmcid", "pmc"):
                if fname in fields:
                    raw_val = fields[fname].strip()
                    if PMID_DIGITS.fullmatch(raw_val):
                        raw_val = f"PMC{raw_val}"
                    found = _extract_id_from_token(raw_val)
                    if found is not None:
                        break
            if found is None and "doi" in fields:
                found = _extract_id_from_token(fields["doi"].replace("\\_", "_"))
            if found is None and "pmid" in fields:
                found = _extract_id_from_token(fields["pmid"], allow_bare_digits=True)
            if found is None and "eprint" in fields:
                found = _extract_id_from_token(fields["eprint"])
            if found is None and "url" in fields:
                found = _extract_id_from_token(fields["url"])
            if found is not None:
                raw_hits.append(found)
            else:
                unrecognized.append(f"@{_sanitize_display(cite_key, 80)}")
    elif suffix in (".csv", ".tsv"):
        delimiter = "\t" if suffix == ".tsv" else ","
        try:
            rows = [r for r in csv.reader(io.StringIO(text), delimiter=delimiter) if any(cell.strip() for cell in r)]
        except csv.Error as e:
            raise SearchError(f"cannot parse reading list {safe_name}: {e}") from e
        if not rows:
            raise SearchError(f"reading list is empty: {safe_name}")
        header_norm = [c.strip().lower().lstrip("#").strip() for c in rows[0]]
        id_cols = sorted(
            ((_KNOWN_ID_HEADERS[h], idx, h) for idx, h in enumerate(header_norm) if h in _KNOWN_ID_HEADERS),
            key=lambda x: (x[0], x[1]),
        )
        data_rows = rows[1:] if id_cols else rows
        for r_idx, row in enumerate(data_rows, start=2 if id_cols else 1):
            row_hits: list[tuple[str, str]] = []
            if id_cols:
                for _, col_idx, col_name in id_cols:
                    if col_idx < len(row) and row[col_idx].strip():
                        is_pmid_col = col_name in ("pmid", "pubmed_id", "pubmed")
                        hit = _extract_id_from_token(
                            row[col_idx],
                            allow_bare_digits=is_pmid_col or col_name in ("paper_id", "id"),
                            min_bare_digits=1 if is_pmid_col else 5,
                        )
                        if hit is not None:
                            row_hits.append(hit)
                            break
            else:
                for cell in row:
                    if cell.strip():
                        row_hits.extend(_extract_ids_from_text_item(cell, allow_bare_digits=True, min_bare_digits=5))
            if row_hits:
                raw_hits.extend(row_hits)
            else:
                preview = _sanitize_display(" ".join(c.strip() for c in row if c.strip()), 80)
                unrecognized.append(f"row {r_idx}: {preview}")
    else:
        for line_no, raw_line in enumerate(text.splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            line_hits = _extract_ids_from_text_item(stripped, allow_bare_digits=True, min_bare_digits=5)
            if line_hits:
                raw_hits.extend(line_hits)
            else:
                unrecognized.append(f"line {line_no}: {_sanitize_display(stripped, 80)}")

    unique_ids: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    duplicates = 0
    for item in raw_hits:
        if item in seen:
            duplicates += 1
        else:
            seen.add(item)
            unique_ids.append(item)

    if not unique_ids:
        raise SearchError(f"no DOIs, PMCIDs, or PMIDs found in {safe_name}")
    if len(unique_ids) > FROM_FILE_MAX_IDS:
        raise SearchError(f"{safe_name} contains {len(unique_ids)} unique IDs (maximum is {FROM_FILE_MAX_IDS})")

    return {
        "source_file": safe_name,
        "format": suffix.lstrip(".") or "txt",
        "ids": unique_ids,
        "duplicates_removed": duplicates,
        "unrecognized": unrecognized,
    }


def _format_id_label(key: tuple[str, str]) -> str:
    kind, val = key
    if kind == "pmid":
        return f"PMID:{val}"
    return val


def _epmc_id_clause(key: tuple[str, str]) -> str:
    kind, val = key
    if kind == "pmcid":
        return f"PMCID:{val}"
    if kind == "ppr":
        return f"(EXT_ID:{val} AND SRC:PPR)"
    if kind == "pmid":
        return f"(EXT_ID:{val} AND SRC:MED)"
    escaped = val.replace("\\", "\\\\").replace('"', '\\"')
    return f'DOI:"{escaped}"'


def _record_keys(record: dict) -> set[tuple[str, str]]:
    keys: set[tuple[str, str]] = set()
    for field in ("pmcid", "pmid", "doi"):
        if val := record.get(field):
            if k := id_key(val):
                keys.add(k)
    if record.get("source") == "PPR" and (rid := record.get("id")):
        if k := id_key(rid):
            keys.add(k)
    return keys


def _reading_list_ineligibility_reason(record: dict, access: str, include_preprints: bool) -> tuple[str, str | None]:
    """Return ``("", published_id)`` when ``record`` may be entered, else ``(reason, published_id)``."""
    is_ppr = record.get("source") == "PPR"
    if is_ppr and not include_preprints:
        return "preprint_requires_include_preprints", None
    if is_ppr and include_preprints:
        ppr_id = record.get("id")
        if not ppr_id or not isinstance(ppr_id, str) or not PPRID.fullmatch(ppr_id):
            raise SearchError(f"unexpected response: preprint result {_sanitize_display(ppr_id, 60)!r} has no valid PPR ID")
        if (pub := _published_version(record)) is not None:
            return "published_preprint", _sanitize_display(pub, 60)
    pub_types = [
        str(t).strip().lower()
        for t in ((record.get("pubTypeList") or {}).get("pubType") or [])
        if isinstance(t, str)
    ]
    if any("retracted" in pt for pt in pub_types):
        return "retracted_publication", None
    if "review" in pub_types:
        return "review_article", None
    if not is_ppr:
        if "research-article" not in pub_types:
            return "not_research_article", None
        if not record.get("pmcid") or record.get("isOpenAccess") != "Y" or record.get("inEPMC") != "Y":
            return "closed_or_no_full_text_in_epmc", None
    reuse = reuse_licence(record.get("license")) is not None
    if access == "reuse" and not reuse:
        return f"licence_not_reuse:{_sanitize_display(record.get('license') or 'none', 60)}", None
    if access == "free" and reuse:
        return "licence_is_reuse_use_default_access", None
    return "", None


def _search_requested_ids(
    requested_ids: list[tuple[str, str]],
    limit: int,
    papers_root: str | Path,
    access: str = "reuse",
    *,
    order: str = "relevance",
    seed: int | None = None,
    upstream: bool = False,
    stale_draft_hours: float = DEFAULT_STALE_DRAFT_HOURS,
    include_preprints: bool = False,
    mode: str = "from_file",
    source_file: str = "",
    query_label: str = "",
    duplicates_removed: int = 0,
    unrecognized: list[str] | None = None,
) -> dict[str, Any]:
    """Resolve a finite list of requested IDs via Europe PMC and separate ready, entered, claimed, ineligible, and unfound papers."""
    entered = entered_ids(papers_root)
    remote = _Upstream(stale_draft_hours=stale_draft_hours) if upstream else None

    skipped_entered_local: list[str] = []
    to_query: list[tuple[str, str]] = []
    for k in requested_ids:
        if k in entered:
            skipped_entered_local.append(_format_id_label(k))
        else:
            to_query.append(k)

    records_by_key: dict[tuple[str, str], dict] = {}
    for start in range(0, len(to_query), FROM_FILE_BATCH_SIZE):
        batch = to_query[start:start + FROM_FILE_BATCH_SIZE]
        batch_query = " OR ".join(_epmc_id_clause(k) for k in batch)
        cursor = "*"
        batch_records: list[dict] = []
        hit_count: int | None = None
        for _page_no in range(5):
            payload = _page(batch_query, cursor, max(PAGE_SIZE, len(batch) * 2))
            if hit_count is None:
                hc = payload.get("hitCount")
                if isinstance(hc, int) and not isinstance(hc, bool) and hc >= 0:
                    hit_count = hc
            results = (payload.get("resultList") or {}).get("result") or []
            if not isinstance(results, list):
                raise SearchError("unexpected response: Europe PMC resultList.result is not a list")
            for rec in results:
                if not isinstance(rec, dict):
                    raise SearchError("unexpected response: a Europe PMC result entry is not an object")
                batch_records.append(rec)
            following = payload.get("nextCursorMark")
            if hit_count is None or len(batch_records) >= hit_count or not results or not following or following == cursor:
                break
            cursor = following
            time.sleep(catalogue.EPMC_PAUSE)
        if hit_count is not None and len(batch_records) < hit_count:
            raise SearchError(f"unexpected response: Europe PMC returned {len(batch_records)} records for hitCount {hit_count}")
        for rec in batch_records:
            rkeys = _record_keys(rec)
            is_ppr = rec.get("source") == "PPR"
            for rk in rkeys:
                prev = records_by_key.get(rk)
                # Prefer a peer-reviewed PMC record over a PPR preprint if both share a DOI.
                if prev is None or (prev.get("source") == "PPR" and not is_ppr):
                    records_by_key[rk] = rec
        if start + FROM_FILE_BATCH_SIZE < len(to_query):
            time.sleep(catalogue.EPMC_PAUSE)

    open_rows: list[dict] = []
    extra_rows: list[dict] = []
    ready_not_shown: list[dict[str, str]] = []
    same_paper_ids: list[dict[str, str]] = []
    rows_by_canonical_key: dict[tuple[str, str], dict] = {}
    ineligible: list[dict[str, str]] = []
    not_found: list[str] = []
    published_preprints: list[dict[str, Any]] = []

    for req_key in to_query:
        req_label = _format_id_label(req_key)
        rec = records_by_key.get(req_key)
        if rec is None:
            not_found.append(req_label)
            continue
        rkeys = _record_keys(rec)
        if rkeys & entered:
            skipped_entered_local.append(req_label)
            continue
        reason, pub_id = _reading_list_ineligibility_reason(rec, access, include_preprints)
        if reason:
            ineligible.append({"id": req_label, "reason": reason})
            if reason == "published_preprint":
                published_preprints.append({"ppr_id": rec.get("id"), "doi": rec.get("doi"), "published_id": pub_id})
            continue
        row = _row(rec, access, include_preprints=include_preprints)
        canonical_id = row.get("ppr_id") or row["pmcid"]
        canonical_key = id_key(canonical_id)
        if canonical_key in rows_by_canonical_key:
            same_paper_ids.append({"id": req_label, "paper_id": canonical_id})
            rows_by_canonical_key[canonical_key].setdefault("requested_ids", []).append(req_label)
            continue
        row["requested_id"] = req_label
        row["requested_ids"] = [req_label]
        rows_by_canonical_key[canonical_key] = row
        row["status"] = remote.status(canonical_id) if remote else "open"
        if row["status"] == "open":
            if len(open_rows) < limit:
                open_rows.append(row)
            else:
                ready_not_shown.append({"id": req_label, "paper_id": canonical_id})
        else:
            extra_rows.append(row)

    if order == "shuffled" and len(open_rows) > 1:
        rng = random.Random(seed)
        for start in range(0, len(open_rows), SHUFFLE_BLOCK):
            block = open_rows[start:start + SHUFFLE_BLOCK]
            rng.shuffle(block)
            open_rows[start:start + SHUFFLE_BLOCK] = block

    n_entered = len(skipped_entered_local) + sum(r["status"] == "entered" for r in extra_rows)
    n_claimed = sum(r["status"] == "claimed" for r in extra_rows)
    state = remote.state if remote else {"repo": UPSTREAM_REPO, "status": "offline"}
    ready_ids = [r.get("paper_id") or r.get("ppr_id") or r["pmcid"] for r in open_rows]
    agent_prompt = (
        f"Read https://agents4bio.com/join.txt and enter these open papers from my reading list in batch mode: "
        f"{', '.join(ready_ids[:10])}"
        + (f" (and {len(ready_ids) - 10} more)" if len(ready_ids) > 10 else "")
        + "."
        if ready_ids
        else ""
    )

    result: dict[str, Any] = {
        "mode": mode,
        "source_file": source_file,
        "query": query_label,
        "hit_count": len(requested_ids) - len(not_found),
        "requested": len(requested_ids),
        "limit": limit,
        "duplicates_removed": duplicates_removed,
        "same_paper_ids": same_paper_ids,
        "unrecognized": list(unrecognized or []),
        "skipped_entered": skipped_entered_local,
        "ineligible": ineligible,
        "not_found": not_found,
        "ready_total": len(open_rows) + len(ready_not_shown),
        "ready_not_shown": ready_not_shown,
        "shown": len(open_rows),
        "entered": n_entered,
        "claimed": n_claimed,
        "page_cap_reached": False,
        "order": order,
        "seed": seed,
        "upstream": state,
        "papers": open_rows + extra_rows,
        "agent_prompt": agent_prompt,
    }
    if include_preprints:
        result["include_preprints"] = True
        result["published_preprints_skipped"] = len(published_preprints)
        result["published_preprints"] = published_preprints
    return result


def _validate_batch_search_args(
    limit: int,
    access: str,
    order: str,
    stale_draft_hours: float,
    include_preprints: bool,
) -> float:
    validated_hours = _validate_stale_draft_hours(stale_draft_hours)
    if order not in ORDERS:
        raise SearchError(f"--order must be one of {list(ORDERS)}, not {order!r}")
    if type(limit) is not int:
        raise SearchError(f"--limit must be a whole number, not {limit!r}")
    if limit < 1:
        raise SearchError("--limit must be at least 1")
    if limit > MAX_LIMIT:
        raise SearchError(f"--limit must be at most {MAX_LIMIT}")
    if access not in ACCESS_FILTERS:
        raise SearchError(f"--access must be one of {list(ACCESS_FILTERS)}, not {access!r}")
    if not isinstance(include_preprints, bool):
        raise SearchError(f"--include-preprints must be a boolean, not {include_preprints!r}")
    return validated_hours


def search_from_file(
    path: str | Path,
    limit: int,
    papers_root: str | Path,
    access: str = "reuse",
    *,
    order: str = "relevance",
    seed: int | None = None,
    upstream: bool = False,
    stale_draft_hours: float = DEFAULT_STALE_DRAFT_HOURS,
    include_preprints: bool = False,
) -> dict[str, Any]:
    """Resolve identifiers from ``path`` via Europe PMC and separate ready, entered, claimed, ineligible, and unfound papers."""
    stale_draft_hours = _validate_batch_search_args(limit, access, order, stale_draft_hours, include_preprints)
    parsed = parse_reading_list(path)
    requested_ids: list[tuple[str, str]] = parsed["ids"]
    return _search_requested_ids(
        requested_ids,
        limit,
        papers_root,
        access,
        order=order,
        seed=seed,
        upstream=upstream,
        stale_draft_hours=stale_draft_hours,
        include_preprints=include_preprints,
        mode="from_file",
        source_file=parsed["source_file"],
        query_label=f"reading list: {parsed['source_file']} ({len(requested_ids)} IDs)",
        duplicates_removed=parsed["duplicates_removed"],
        unrecognized=parsed["unrecognized"],
    )


def search_quest(
    slug: str,
    limit: int,
    papers_root: str | Path,
    access: str = "reuse",
    *,
    order: str = "shuffled",
    seed: int | None = None,
    upstream: bool = False,
    stale_draft_hours: float = DEFAULT_STALE_DRAFT_HOURS,
    include_preprints: bool = False,
    quests_path: str | Path | None = None,
) -> dict[str, Any]:
    """Resolve finite target PMCIDs of curated quest ``slug`` via Europe PMC."""
    stale_draft_hours = _validate_batch_search_args(limit, access, order, stale_draft_hours, include_preprints)
    try:
        quest = quests.get_quest(slug, path=quests_path or quests.QUESTS_FILE)
    except quests.QuestError as exc:
        raise SearchError(str(exc)) from exc
    if quest["status"] == "archived":
        raise SearchError(f"quest {slug!r} is archived")

    requested_ids: list[tuple[str, str]] = [("pmcid", pmcid) for pmcid in quest["pmcids"]]
    result = _search_requested_ids(
        requested_ids,
        limit,
        papers_root,
        access,
        order=order,
        seed=seed,
        upstream=upstream,
        stale_draft_hours=stale_draft_hours,
        include_preprints=include_preprints,
        mode="quest",
        source_file=f"quest:{quest['slug']}",
        query_label=f"quest: {quest['slug']} ({len(requested_ids)} target PMCIDs)",
    )
    entered_count = int(result["entered"])
    goal = int(quest["goal_count"])
    result["quest"] = {
        "slug": quest["slug"],
        "title": quest["title"],
        "summary": quest["summary"],
        "status": quest["status"],
        "proposer": quest["proposer"],
        "goal_count": goal,
        "total_targets": len(quest["pmcids"]),
        "entered": entered_count,
        "remaining": max(0, goal - entered_count),
    }
    return result


def render_quest(result: dict[str, Any]) -> str:
    """Format the output of ``search_quest`` for terminal display."""
    q = result["quest"]
    lines = [
        f"quest: {q['slug']} — {q['title']} ({q['entered']}/{q['goal_count']} entered; {q['remaining']} remaining)",
    ]
    body = render_from_file(result)
    # Replace the generic 'reading list:' first line from render_from_file with the quest header
    body_lines = body.splitlines()
    if body_lines and body_lines[0].startswith("reading list:"):
        lines.extend(body_lines[1:])
    else:
        lines.extend(body_lines)
    return "\n".join(lines)


def render_from_file(result: dict[str, Any]) -> str:
    """Format the output of ``search_from_file`` for terminal display."""
    src_label = _sanitize_display(result.get("source_file"), 120)
    ready_not_shown = result.get("ready_not_shown") or []
    same_paper_ids = result.get("same_paper_ids") or []
    lines = [
        f"reading list: {src_label} ({result['requested']} unique IDs; "
        f"{result['duplicates_removed']} duplicates removed)",
        f"{result['shown']} open papers ready to enter; {result['entered']} already entered, "
        f"{result['claimed']} claimed by open PR, {len(result['ineligible'])} ineligible, "
        f"{len(result['not_found'])} not found in Europe PMC.",
    ]
    if ready_not_shown:
        preview = ", ".join(_sanitize_display(it.get("id"), 60) for it in ready_not_shown[:5])
        suffix = f" (+{len(ready_not_shown) - 5} more)" if len(ready_not_shown) > 5 else ""
        lines.append(
            f"{len(ready_not_shown)} more ready, not shown (--limit {result.get('limit', result['shown'])}): "
            f"{preview}{suffix}"
        )
    if same_paper_ids:
        preview = ", ".join(
            f"{_sanitize_display(it.get('id'), 50)} -> {_sanitize_display(it.get('paper_id'), 30)}"
            for it in same_paper_ids[:5]
        )
        suffix = f" (+{len(same_paper_ids) - 5} more)" if len(same_paper_ids) > 5 else ""
        lines.append(f"{len(same_paper_ids)} additional IDs matched an already-listed paper: {preview}{suffix}")
    if note := published_preprints_note(result):
        lines.append(note)
    if result["unrecognized"]:
        preview = ", ".join(_sanitize_display(x, 80) for x in result["unrecognized"][:5])
        suffix = f" (+{len(result['unrecognized']) - 5} more)" if len(result["unrecognized"]) > 5 else ""
        lines.append(f"Unrecognized entries ({len(result['unrecognized'])}): {preview}{suffix}")
    if result["ineligible"]:
        preview = ", ".join(
            f"{_sanitize_display(it.get('id'), 60)} ({_sanitize_display(it.get('reason'), 60)})"
            for it in result["ineligible"][:5]
        )
        suffix = f" (+{len(result['ineligible']) - 5} more)" if len(result['ineligible']) > 5 else ""
        lines.append(f"Ineligible papers ({len(result['ineligible'])}): {preview}{suffix}")
    if result["not_found"]:
        preview = ", ".join(_sanitize_display(x, 60) for x in result["not_found"][:5])
        suffix = f" (+{len(result['not_found']) - 5} more)" if len(result['not_found']) > 5 else ""
        lines.append(f"Not found in Europe PMC ({len(result['not_found'])}): {preview}{suffix}")
    state = result["upstream"]
    if state["status"] == "checked":
        lines.append(f"{state['repo']} was checked: {state['entered']} entered upstream, "
                     f"{state['claimed']} claimed by an open pull request.")
    lines += upstream_notes(state)
    open_rows = [r for r in result["papers"] if r["status"] == "open"]
    if not open_rows:
        return "\n".join(lines)
    show_preprints = bool(result.get("include_preprints")
                          or any(r.get("ppr_id") or r.get("pmcid") is None for r in open_rows))
    columns = ["paper_id", *COLUMNS[1:]] if show_preprints else COLUMNS
    cells = []
    for r in open_rows:
        row_cells = []
        for c in columns:
            if c == "paper_id":
                row_cells.append(r.get("paper_id") or r.get("ppr_id") or r.get("pmcid") or "-")
            elif c == "title":
                row_cells.append(f"[preprint] {r['title']}" if show_preprints and r.get("preprint") else r["title"])
            else:
                row_cells.append({True: "yes", False: "no", None: "-"}.get(r[c], r[c]))
        cells.append(row_cells)
    widths = [max(len(str(x)) for x in col) for col in zip(columns, *cells)]
    for line in [columns] + cells:
        lines.append("  ".join(str(x).ljust(w) for x, w in zip(line, widths)).rstrip())
    if result.get("agent_prompt"):
        lines.append("")
        lines.append(f"Suggested agent prompt: {result['agent_prompt']}")
    return "\n".join(lines)
