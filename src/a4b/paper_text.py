"""The text of an open-access paper at check time, fetched from NCBI's PMC open-data mirror (Europe PMC only for a
paper the mirror does not hold) and kept outside the repository.

Every reader of paper text (the gate, the review checks, the desk and the contributor CLI) goes through this module, so
a PMCID has one text source. The mirror is listed for the PMCID, the highest version is read (its JSON, then its XML,
whose md5 must match the JSON), and only an empty listing sends the fetch to Europe PMC. A mirror error, a bad md5 or a
malformed JSON is a ``PaperTextError`` after the usual tries, never a switch to Europe PMC. The converted text is kept in
a cache folder the caller names, stamped with its source. The folder must not be inside a git working tree, so no paper
text is ever committed.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from typing import Callable, NamedTuple, TypeVar

from a4b.grounding import sentence_sha256, sentence_short_anchor, split_sentences
from a4b.paper_search import CC_URL

REST = "https://www.ebi.ac.uk/europepmc/webservices/rest"
MIRROR = "https://pmc-oa-opendata.s3.amazonaws.com"
EPMC_SOURCE = "europepmc"
MIRROR_SOURCE = re.compile(r"pmc-mirror:PMC[0-9]+\.[1-9][0-9]*")
USER_AGENT = "python-urllib"
TIMEOUT_SECONDS = 60
TRIES = 3
PAUSE_SECONDS = 5
MAX_REPLY_BYTES = 50_000_000
CACHE_ENV = "A4B_TEXT_CACHE"
SENTENCES_TSV_HEADER = "sentence_index\tshort_anchor\tsentence_sha256\ttext"
T = TypeVar("T")
SKIP_INSIDE = {"ref-list", "tr", "front-stub", "object-id"}


class PaperTextError(Exception):
    """The text of a paper could not be had."""


class NoFullText(PaperTextError):
    """Europe PMC has no full text for this paper (and the mirror does not hold it)."""


class _MirrorFault(ValueError):
    """The mirror answered, but not with what its own listing or JSON promised."""


class ArticleRecord(NamedTuple):
    """A paper's text and what is known about where it came from. ``where`` is ``fetched`` or ``cache``; ``source``
    is ``pmc-mirror:PMC<id>.<version>`` or ``europepmc``. ``cc_urls`` and ``licence_code`` (the mirror JSON's
    ``license_code``) are filled only by a fetch, not by a cache hit."""
    text: str
    where: str
    ids: dict[str, str]
    source: str
    cc_urls: list[str]
    licence_code: str | None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def _make_opener(*handlers: urllib.request.BaseHandler) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_NoRedirect, *handlers)


_OPENER = _make_opener()


def article_ids(xml_bytes: bytes) -> dict[str, str]:
    """The identifiers the article states about itself: ``pmcid``, ``pmid`` and ``doi`` when present."""
    ids: dict[str, str] = {}
    for elem in ET.fromstring(xml_bytes).findall("./front/article-meta/article-id"):
        kind, value = elem.get("pub-id-type"), _text_of(elem)
        if kind in {"pmcid", "pmc"} and value:
            ids["pmcid"] = f"PMC{value[3:]}" if value.upper().startswith("PMC") else f"PMC{value}"
        elif kind in {"pmid", "doi"} and value:
            ids[kind] = value
    return ids


def article_cc_urls(xml_bytes: bytes) -> list[str]:
    """Creative Commons URLs found in the article's ``<permissions>`` metadata (text and attributes)."""
    root = ET.fromstring(xml_bytes)
    found: list[str] = []
    seen: set[str] = set()
    for perm in root.findall("./front/article-meta/permissions"):
        chunks: list[str] = []
        for elem in perm.iter():
            chunks.extend(str(v) for v in elem.attrib.values())
            if elem.text:
                chunks.append(elem.text)
            if elem.tail:
                chunks.append(elem.tail)
        for chunk in chunks:
            for match in CC_URL.finditer(chunk.lower()):
                url = match.group(0)
                if url not in seen:
                    seen.add(url)
                    found.append(url)
    return found


def _text_of(elem: ET.Element) -> str:
    return re.sub(r"\s+", " ", "".join(elem.itertext())).strip()


def jats_to_text(xml_bytes: bytes) -> str:
    """The article as plain text: title, section headings, figure and table labels, paragraphs and table rows
    (cells joined by tabs). A blank line comes before each heading, label and paragraph. The reference list is left
    out."""
    lines: list[str] = []
    stack = [(ET.fromstring(xml_bytes), None, False, False)]
    while stack:
        elem, parent_tag, in_paragraph, in_title_group = stack.pop()
        tag = elem.tag
        if tag == "article-title" and in_title_group:
            lines.append(f"# {_text_of(elem)}")
        elif tag == "title":
            lines.append(f"\n## {_text_of(elem)}")
        elif tag == "label" and parent_tag in {"fig", "table-wrap"}:
            lines.append(f"\n[{_text_of(elem)}]")
        elif tag == "p" and not in_paragraph:
            lines.append(f"\n{_text_of(elem)}")
        elif tag == "tr":
            lines.append("\t".join(_text_of(cell) for cell in elem if cell.tag in {"td", "th"}))
        if tag in SKIP_INSIDE:
            continue
        below = (tag, in_paragraph or tag == "p", in_title_group or tag == "title-group")
        stack.extend((child, *below) for child in reversed(elem))
    return "\n".join(line for line in lines if line.strip()) + "\n"


def _http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with _OPENER.open(req, timeout=TIMEOUT_SECONDS) as resp:
        body = resp.read(MAX_REPLY_BYTES + 1)
    if len(body) > MAX_REPLY_BYTES:
        raise OSError(f"the reply is larger than {MAX_REPLY_BYTES} bytes")
    return body


def _inside_git_tree(folder: Path) -> Path | None:
    for parent in (folder, *folder.parents):
        if (parent / ".git").exists():
            return parent
    return None


def _validate_outside_git_tree(target: str | Path, *, what: str, is_dir: bool) -> Path:
    """Validate that ``target`` lies outside any git working tree (checking both logical and resolved paths).

    Ancestor symlinks outside any git repository (such as ``/tmp -> /private/tmp`` and ``/var -> /private/var`` on
    macOS) are permitted; a symlink at the file target itself is refused.
    """
    raw_str = str(target)
    if not raw_str.strip():
        raise PaperTextError(f"{what} must not be empty")
    expanded = Path(os.path.expanduser(raw_str))
    logical = Path(os.path.abspath(expanded))
    resolved = logical.resolve()
    tree = _inside_git_tree(logical) or _inside_git_tree(resolved)
    if tree is not None:
        raise PaperTextError(
            f"{target}: {what} is inside a git working tree ({tree}); name a folder outside any repository"
        )
    if not is_dir:
        if expanded.is_symlink() or logical.is_symlink():
            raise PaperTextError(f"{target}: {what} is a symbolic link; refused")
        if resolved.is_dir():
            raise PaperTextError(f"{target}: {what} is a folder, not a file")
    return resolved


def cache_path(pmcid: str, cache_dir: str | Path) -> Path:
    return Path(cache_dir) / f"{pmcid}.txt"


def ids_path(pmcid: str, cache_dir: str | Path) -> Path:
    return Path(cache_dir) / f"{pmcid}.ids.json"


def sentences_path(pmcid: str, cache_dir: str | Path) -> Path:
    return Path(cache_dir) / f"{pmcid}.sentences.tsv"


def default_cache_dir() -> Path | None:
    value = os.environ.get(CACHE_ENV)
    return Path(value) if value else None


def source_path(pmcid: str, cache_dir: str | Path) -> Path:
    return Path(cache_dir) / f"{pmcid}.source"


def _sanitize_tsv_cell(value: str) -> str:
    return value.replace("\t", " ").replace("\r", " ").replace("\n", " ")


def format_sentences_tsv(text: str) -> str:
    """Format paper text into a 1-based numbered TSV matching check_closed_access_grounding and sentence_locator."""
    lines = [SENTENCES_TSV_HEADER]
    for idx, sent in enumerate(split_sentences(text), start=1):
        sha = sentence_sha256(sent)
        anchor = sentence_short_anchor(sent)
        lines.append(f"{idx}\t{_sanitize_tsv_cell(anchor)}\t{sha}\t{_sanitize_tsv_cell(sent)}")
    return "\n".join(lines) + "\n"


def _write_sentences_tsv_content(content: str, out_path: Path | str) -> Path:
    target = _validate_outside_git_tree(out_path, what="the sentences TSV path", is_dir=False)
    tmp_name: str | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink():
            raise PaperTextError(f"{out_path}: the sentences TSV path is a symbolic link; refused")
        if target.is_dir():
            raise PaperTextError(f"{out_path}: the sentences TSV path is a folder, not a file")
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_name, target)
    except PaperTextError:
        raise
    except OSError as exc:
        raise PaperTextError(f"{out_path}: the sentences TSV cannot be written: {type(exc).__name__}: {exc}") from exc
    finally:
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)
    return target


def write_sentences_tsv(text: str, out_path: Path | str) -> Path:
    """Atomically write a numbered sentences TSV with precomputed short_anchor and sentence_sha256.

    Refuses any path inside a git working tree or a target path that is a symbolic link.
    """
    return _write_sentences_tsv_content(format_sentences_tsv(text), out_path)


def _tries(attempt: Callable[[], T], failure: str) -> T:
    last: Exception | None = None
    for number in range(TRIES):
        if number:
            time.sleep(PAUSE_SECONDS)
        try:
            return attempt()
        except (OSError, http.client.HTTPException, ET.ParseError, ValueError) as exc:
            last = exc
    raise PaperTextError(f"{failure} after {TRIES} tries; last failure: {type(last).__name__}: {last}") from last


S3_NAMESPACE = "http://s3.amazonaws.com/doc/2006-03-01/"


def _listing_versions(pmcid: str, body: bytes) -> list[int]:
    """The versions of ``pmcid`` a mirror listing names, ascending. Only a listing that names nothing is empty; any
    reply that is not exactly the listing asked for, or that names anything but ``PMC<id>.<n>/``, is a ``_MirrorFault``."""
    body.decode("utf-8")
    root = ET.fromstring(body)
    if root.tag != f"{{{S3_NAMESPACE}}}ListBucketResult":
        raise _MirrorFault(f"the mirror's listing is a {root.tag!r} document, not an S3 ListBucketResult")
    field = lambda name: [e for e in root if e.tag == f"{{{S3_NAMESPACE}}}{name}"]
    prefix, truncated = field("Prefix"), field("IsTruncated")
    if len(prefix) != 1 or prefix[0].text != f"{pmcid}.":
        raise _MirrorFault(f"the mirror's listing does not echo the prefix {pmcid}.")
    if len(truncated) != 1 or (truncated[0].text or "").strip().lower() != "false":
        raise _MirrorFault("the mirror's listing is truncated or does not say it is complete")
    names = [e.findtext(f"{{{S3_NAMESPACE}}}Prefix") for e in field("CommonPrefixes")]
    names += [e.findtext(f"{{{S3_NAMESPACE}}}Key") for e in field("Contents")]
    versions = set()
    for name in names:
        found = re.fullmatch(rf"{pmcid}\.([1-9][0-9]*)/", name or "")
        if not found:
            raise _MirrorFault(f"the mirror's listing names {name!r}, which is not a version folder of {pmcid}")
        versions.add(int(found[1]))
    return sorted(versions)


def _mirror_versions(pmcid: str) -> list[int]:
    """The versions of ``pmcid`` the mirror holds, ascending. The listing prefix ends in a dot, so PMC123 never matches
    PMC1234."""
    return _listing_versions(pmcid, _http_get(f"{MIRROR}/?list-type=2&prefix={pmcid}.&delimiter=/"))


def _mirror_article(pmcid: str) -> ArticleRecord | None:
    """One try at the mirror: ``None`` when it holds no version of ``pmcid``, else the highest version's article."""
    versions = _mirror_versions(pmcid)
    if not versions:
        return None
    version = versions[-1]
    base = f"{MIRROR}/{pmcid}.{version}/{pmcid}.{version}"
    meta = json.loads(_http_get(f"{base}.json"))
    if not isinstance(meta, dict) or meta.get("pmcid") != pmcid or meta.get("version") != version:
        raise _MirrorFault(f"{base}.json does not describe {pmcid} version {version}")
    code = meta.get("license_code")
    if code is not None and not isinstance(code, str):
        raise _MirrorFault(f"{base}.json has a license_code that is not text")
    expected = re.search(r"[?&]md5=([0-9a-f]{32})(?![0-9a-f])", str(meta.get("xml_url")))
    if expected is None:
        raise _MirrorFault(f"{base}.json states no md5 for the XML")
    xml = _http_get(f"{base}.xml")
    if hashlib.md5(xml).hexdigest() != expected[1]:
        raise _MirrorFault(f"{base}.xml does not match the md5 in the JSON")
    text = jats_to_text(xml)
    if not text.strip():
        raise _MirrorFault(f"{base}.xml holds an article with no text")
    return ArticleRecord(text, "fetched", article_ids(xml), f"pmc-mirror:{pmcid}.{version}", article_cc_urls(xml), code)


def _europepmc_article(pmcid: str) -> ArticleRecord:
    url = f"{REST}/{pmcid}/fullTextXML"
    last: Exception | None = None
    for attempt in range(TRIES):
        if attempt:
            time.sleep(PAUSE_SECONDS)
        try:
            xml = _http_get(url)
            text, ids, cc_urls = jats_to_text(xml), article_ids(xml), article_cc_urls(xml)
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise NoFullText(f"{pmcid}: Europe PMC has no full text for this paper") from exc
            last = exc
        except (OSError, http.client.HTTPException, ET.ParseError) as exc:
            last = exc
    else:
        raise PaperTextError(f"{pmcid}: fetch failed after {TRIES} tries; last failure: {type(last).__name__}: {last}") from last
    if not text.strip():
        raise NoFullText(f"{pmcid}: Europe PMC returned an article with no text")
    return ArticleRecord(text, "fetched", ids, EPMC_SOURCE, cc_urls, None)


def _fetch_bundle(pmcid: str) -> ArticleRecord:
    mirrored = _tries(lambda: _mirror_article(pmcid), f"{pmcid}: the PMC mirror failed")
    return mirrored if mirrored is not None else _europepmc_article(pmcid)


def fetch_open_access_bundle(pmcid: str) -> ArticleRecord:
    """Fetch the article in memory (no cache), with its licence inputs."""
    if not re.fullmatch(r"PMC[0-9]+", str(pmcid)):
        raise PaperTextError(f"{pmcid!r}: not a PMCID (PMC followed by ASCII digits)")
    return _fetch_bundle(pmcid)


def fetch_open_access_text(pmcid: str, cache_dir: str | Path | None) -> tuple[str, str]:
    """(text, where it came from) for ``pmcid``; see ``fetch_open_access_record``."""
    return fetch_open_access_article(pmcid, cache_dir)[:2]


def fetch_open_access_article(pmcid: str, cache_dir: str | Path | None) -> tuple[str, str, dict[str, str]]:
    """(text, where it came from, identifiers the article states about itself); see ``fetch_open_access_record``."""
    record = fetch_open_access_record(pmcid, cache_dir)
    return record.text, record.where, record.ids


def _cached_record(pmcid: str, folder: Path) -> ArticleRecord | None:
    cached, cached_ids, stamp = cache_path(pmcid, folder), ids_path(pmcid, folder), source_path(pmcid, folder)
    for path in (cached, cached_ids, stamp):
        if path.is_dir():
            raise IsADirectoryError(f"{path} is a folder")
    if not cached.is_file():
        return None
    text = cached.read_text(encoding="utf-8")
    if not (text.strip() and cached_ids.is_file()):
        return None
    ids = json.loads(cached_ids.read_text(encoding="utf-8"))
    if not isinstance(ids, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in ids.items()):
        raise ValueError(f"{cached_ids} does not hold a JSON object of string identifiers")
    if not stamp.is_file():
        return None
    source = stamp.read_text(encoding="utf-8").strip()
    if source != EPMC_SOURCE and not (MIRROR_SOURCE.fullmatch(source) and source.startswith(f"pmc-mirror:{pmcid}.")):
        return None
    return ArticleRecord(text, "cache", ids, source, [], None)


def fetch_open_access_record(pmcid: str, cache_dir: str | Path | None) -> ArticleRecord:
    """The article for ``pmcid``: from ``cache_dir`` when it holds the text, identifiers and a source stamp, else
    fetched (kept in ``cache_dir`` afterwards; with no ``cache_dir`` it is held in memory only). A cache entry with no
    stamp, from before the source was recorded, is ignored and replaced. A cached text is used only after the mirror is
    listed once: a Europe PMC text while the mirror lists no version of the paper, a mirror text while the stamp names
    the highest listed version. A listing that cannot be had is a ``PaperTextError``, never the cached copy. Raises ``NoFullText`` when neither source has the paper and
    ``PaperTextError`` for any other failure, including a cache folder that cannot be used."""
    if not re.fullmatch(r"PMC[0-9]+", str(pmcid)):
        raise PaperTextError(f"{pmcid!r}: not a PMCID (PMC followed by ASCII digits)")
    if cache_dir is None:
        return _fetch_bundle(pmcid)
    folder = _validate_outside_git_tree(cache_dir, what="the text cache", is_dir=True)
    cached = cache_path(pmcid, folder)
    cached_ids = ids_path(pmcid, folder)
    stamp = source_path(pmcid, folder)
    cached_sentences = sentences_path(pmcid, folder)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        hit = _cached_record(pmcid, folder)
        if hit is None:
            if cached_sentences.is_symlink():
                raise PaperTextError(f"{cached_sentences}: the sentences TSV path is a symbolic link; refused")
            if cached_sentences.is_dir():
                raise IsADirectoryError(f"{cached_sentences} is a folder")
            fd, probe = tempfile.mkstemp(dir=folder, prefix=f"{pmcid}.", suffix=".tmp")
            os.close(fd)
            Path(probe).unlink()
    except PaperTextError:
        raise
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise PaperTextError(f"{cache_dir}: the text cache cannot be used: {type(exc).__name__}: {exc}") from exc
    if hit is not None:
        versions = _tries(lambda: _mirror_versions(pmcid), f"{pmcid}: the PMC mirror failed")
        if (hit.source == EPMC_SOURCE and not versions) or (
            hit.source != EPMC_SOURCE and versions and hit.source == f"pmc-mirror:{pmcid}.{versions[-1]}"
        ):
            expected_tsv = format_sentences_tsv(hit.text)
            needs_tsv = True
            if cached_sentences.is_file() and not cached_sentences.is_symlink():
                try:
                    needs_tsv = cached_sentences.read_text(encoding="utf-8") != expected_tsv
                except (OSError, UnicodeDecodeError):
                    needs_tsv = True
            if needs_tsv:
                try:
                    _write_sentences_tsv_content(expected_tsv, cached_sentences)
                except PaperTextError as exc:
                    if "inside a git working tree" in str(exc):
                        raise
                    print(f"warning: could not update {cached_sentences}: {exc}", file=sys.stderr)
            return hit
    if cached_sentences.is_symlink():
        raise PaperTextError(f"{cached_sentences}: the sentences TSV path is a symbolic link; refused")
    if cached_sentences.is_dir():
        raise PaperTextError(f"{cache_dir}: the text cache cannot be used: IsADirectoryError: {cached_sentences} is a folder")
    record = _fetch_bundle(pmcid)
    sentences_content = format_sentences_tsv(record.text)
    pending: list[str] = []
    try:
        if cached_sentences.is_symlink():
            raise PaperTextError(f"{cached_sentences}: the sentences TSV path is a symbolic link; refused")
        for content in (record.text, json.dumps(record.ids), sentences_content, record.source):
            handle_fd, handle_tmp = tempfile.mkstemp(dir=folder, prefix=f"{pmcid}.", suffix=".tmp")
            pending.append(handle_tmp)
            with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
                handle.write(content)
        stamp.unlink(missing_ok=True)
        os.replace(pending[1], cached_ids)
        os.replace(pending[0], cached)
        os.replace(pending[2], cached_sentences)
        os.replace(pending[3], stamp)
    except PaperTextError:
        raise
    except OSError as exc:
        raise PaperTextError(f"{cache_dir}: the text cache cannot be used: {type(exc).__name__}: {exc}") from exc
    finally:
        for name in pending:
            Path(name).unlink(missing_ok=True)
    return record
