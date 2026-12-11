"""Single-command mechanical paper staging (`a4b prep-paper`, KAN-279).

Stages full text, sentence hashes, figures (with ``.webp`` to ``.png`` conversion), supplemental file
inventory, starter ``paper_draft.yaml`` (format 0.4), starter ``pr_body.md``, and ``prep_summary.json``
strictly outside any git repository.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, NoReturn
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

import yaml

from a4b import catalogue, data_tables, figures, paper_check_v02, paper_search, paper_text, playbooks, submit
from a4b.charset import is_forbidden_char
from a4b.registry import find_repo_root
from a4b.yaml_bounds import BoundedSafeLoader

PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$", re.ASCII)
MAX_FIGURE_PIXELS = 40_000_000
_CONVERT_TIMEOUT_S = 30.0
_PR_SEARCH_LIMIT = 30
EXIT_INCOMPLETE = 5
EXIT_USAGE = 3
SENTENCES_TSV_HEADER = paper_text.SENTENCES_TSV_HEADER
_CC_URL_VERSIONED_RE = re.compile(
    r"(?:https?:)?//(?:www\.)?creativecommons\.org/"
    r"(?:licenses/(by(?:-(?:nc|nd|sa))*)|publicdomain/(zero))"
    r"(?:/([0-9]+(?:\.[0-9]+)?))?",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(r"\b((?:19|20)[0-9]{2})\b")
_PUB_DATE_PRIORITY = {
    "epub": 0,
    "ppub": 0,
    "epub-ppub": 0,
    "collection": 0,
    "pub": 0,
    "pmc-release": 1,
    "": 1,
}
_HREF_KEYS = ("{http://www.w3.org/1999/xlink}href", "xlink:href", "href")
_SUPP_TAGS = {"supplementary-material", "media", "inline-supplementary-material"}
_XML_SKIP_TAGS = {"ref-list", "mixed-citation", "element-citation", "sub-article", "related-article", "article-id"}
_PR_QUERY_TIMEOUT_S = 30.0
_PR_GH_FIELDS = "number,url,state,isDraft,title,headRefName,updatedAt,mergedAt,closedAt,body"
_FALLBACK_PR_TEMPLATE = """Paper: PMC<id>
Agent: <tool, e.g. claude-code, codex, agy>
Model: <model>

Keep `Paper:`, `Agent:`, and `Model:` each on its own line. If your tool does not tell you your model name, ask the person running you and write what they say; do not write "undisclosed" or a guess.

- [ ] `a4b check-paper` printed `RESULT: passed` on this folder
- [ ] No paper text in the commit beyond the quotes the format holds
- [ ] No absolute paths or home folders in any file
- [ ] Only files in one folder under `papers/` are changed

Run log: for each main finding, entered, entered with a loss, or left out, and why.

If you stopped, add a line `Blocked: <step>, <heading from docs/JOIN.md>, <reason>`.
If the model declined the paper, also include the model and any request ID, and close this pull request.

Licence: By opening a pull request under `papers/`, `registry/`, `schema/`, `concepts/`, or `signatures/`, you license your contribution under CC BY 4.0 (`LICENSE-DATA.md`). Code contributions are licensed under the MIT licence (`LICENSE`).
"""


class PrepPaperError(RuntimeError):
    """Base error for `a4b prep-paper` failures."""

    def __init__(self, message: str, *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class PrepRefusedError(PrepPaperError):
    """Input or target path was refused by safety or validation rules."""

    def __init__(self, message: str) -> None:
        super().__init__(message, exit_code=1)


class PaperClaimedError(PrepPaperError):
    """Paper is already entered locally, merged, or claimed by an open PR."""

    def __init__(self, message: str) -> None:
        super().__init__(message, exit_code=2)


class PrepFetchError(PrepPaperError):
    """A required upstream fetch failed."""

    def __init__(self, message: str) -> None:
        super().__init__(message, exit_code=4)


@dataclass(frozen=True)
class XmlArticle:
    """Fetched article XML, converted plain text, and source metadata."""

    xml: bytes
    text: str
    ids: dict[str, str]
    source: str
    cc_urls: list[str]
    licence_code: str | None
    mirror_version: int | None
    mirror_meta: dict[str, Any] | None


def validate_pmcid(pmcid: Any) -> str:
    """Validate strict ``^PMC[0-9]+$`` ASCII identifier."""
    if not isinstance(pmcid, str) or not PMCID_RE.fullmatch(pmcid):
        raise PrepRefusedError(f"{pmcid!r}: invalid PMCID (expected PMC followed by ASCII digits)")
    return pmcid


def _refuse_symlink_leaf(path: Path, label: str) -> None:
    """Refuse ``path`` itself if it is a symbolic link."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise PrepRefusedError(f"{label}: cannot inspect {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise PrepRefusedError(f"{label}: refusing symbolic link {path}")


def _resolve_path(path: Path, label: str) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError) as exc:
        raise PrepRefusedError(f"{label}: cannot resolve path {path}: {exc}") from exc


def validate_scratch_out(out_dir: str | Path, pmcid: str) -> Path:
    """Validate ``--out`` is strictly outside any git repository with no traversal or staging leaf symlinks.

    ``--out`` itself and its ancestors may be symbolic links (for example macOS ``/tmp`` -> ``/private/tmp``
    or a CloudStorage/Dropbox link) as long as both logical and resolved paths sit outside every git working
    tree. Symlinks at ``<out>/<PMCID>``, ``figures/``, or any output file are always refused.

    Returns the resolved paper staging directory ``<resolved_out>/<PMCID>`` (or ``<resolved_out>`` if
    ``--out`` already ends with ``<PMCID>``).
    """
    validate_pmcid(pmcid)
    raw = os.fspath(out_dir) if isinstance(out_dir, (str, Path)) else ""
    if not isinstance(raw, str) or not raw.strip():
        raise PrepRefusedError("--out must name a scratch folder outside any git repository")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise PrepRefusedError("--out contains control characters")
    raw_path = Path(raw)
    if ".." in raw_path.parts:
        raise PrepRefusedError(f"{out_dir}: refusing parent-directory traversal ('..') in --out")

    abs_out = Path(os.path.abspath(os.path.expanduser(raw)))
    resolved_out = _resolve_path(abs_out, str(out_dir))

    tree = paper_text._inside_git_tree(abs_out) or paper_text._inside_git_tree(resolved_out)
    if tree is not None:
        raise PrepRefusedError(
            f"{out_dir}: folder is inside a git repository ({tree}); paper files must stay outside any repository"
        )
    if resolved_out.exists() and not resolved_out.is_dir():
        raise PrepRefusedError(f"{out_dir}: path exists and is not a folder")

    if abs_out.name == pmcid:
        _refuse_symlink_leaf(abs_out, str(out_dir))
        stage_dir = resolved_out
    else:
        stage_dir = resolved_out / pmcid
    _refuse_symlink_leaf(stage_dir, str(stage_dir))
    resolved_stage = _resolve_path(stage_dir, str(stage_dir))
    tree_stage = paper_text._inside_git_tree(stage_dir) or paper_text._inside_git_tree(resolved_stage)
    if tree_stage is not None:
        raise PrepRefusedError(
            f"{stage_dir}: staging folder is inside a git repository ({tree_stage}); refusing to write"
        )
    if stage_dir.exists() and not stage_dir.is_dir():
        raise PrepRefusedError(f"{stage_dir}: staging target exists and is not a folder")

    figs_dir = stage_dir / "figures"
    _refuse_symlink_leaf(figs_dir, str(figs_dir))
    if os.path.lexists(figs_dir) and not figs_dir.is_dir():
        raise PrepRefusedError(f"{figs_dir}: figures path exists and is not a folder")

    return stage_dir


def _assert_safe_output_file(target: Path, stage_dir: Path) -> None:
    if target.is_symlink():
        raise PrepRefusedError(f"{target}: refusing to overwrite symbolic link")
    if target.is_dir():
        raise PrepRefusedError(f"{target}: target exists as a folder, refusing to overwrite")
    if target.parent.is_symlink():
        raise PrepRefusedError(f"{target.parent}: refusing symbolic link parent folder")
    resolved_stage = _resolve_path(stage_dir, str(stage_dir))
    resolved_parent = _resolve_path(target.parent, str(target.parent))
    try:
        resolved_parent.relative_to(resolved_stage)
    except ValueError as exc:
        raise PrepRefusedError(f"{target}: escapes staging folder {stage_dir}") from exc
    if paper_text._inside_git_tree(resolved_parent) is not None:
        raise PrepRefusedError(f"{target}: resolves inside a git repository")


def _write_text_atomic(target: Path, content: str, stage_dir: Path) -> None:
    _assert_safe_output_file(target, stage_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_name, target)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def _pmcid_token_re(pmcid: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(pmcid)}(?![0-9])")


def _pr_matches_pmcid(item: dict[str, Any], pmcid: str) -> bool:
    pat = _pmcid_token_re(pmcid)
    head_ref = item.get("headRefName") or ""
    if isinstance(head_ref, str) and (head_ref == pmcid or pat.search(head_ref)):
        return True
    title = item.get("title") or ""
    if isinstance(title, str) and pat.search(title):
        return True
    body = item.get("body") or ""
    if isinstance(body, str) and re.search(rf"(?im)^Paper:\s*{re.escape(pmcid)}\b", body):
        return True
    return False


def _query_prs_via_gh(pmcid: str, repo: str) -> list[dict[str, Any]]:
    gh_bin = shutil.which("gh")
    if not gh_bin:
        raise FileNotFoundError("gh CLI is not installed")
    cmd = [
        gh_bin,
        "pr",
        "list",
        "--repo",
        repo,
        "--state",
        "all",
        "--search",
        pmcid,
        "--limit",
        str(_PR_SEARCH_LIMIT + 1),
        "--json",
        _PR_GH_FIELDS,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_PR_QUERY_TIMEOUT_S, check=False)
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"gh pr list failed: {msg}")
    try:
        payload = json.loads(proc.stdout)
    except ValueError as exc:
        raise RuntimeError(f"gh pr list returned invalid JSON: {exc}") from exc
    if not isinstance(payload, list) or not all(isinstance(p, dict) for p in payload):
        raise RuntimeError("gh pr list returned unexpected JSON shape")
    return payload


def _query_prs_via_github_api(pmcid: str, repo: str) -> list[dict[str, Any]]:
    query = urllib.parse.quote(f"repo:{repo} is:pr {pmcid}", safe="")
    url = f"{paper_search.GITHUB_API}/search/issues?q={query}&per_page=30"
    headers = {"User-Agent": catalogue.USER_AGENT, "Accept": "application/vnd.github+json"}
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if token:
        if not paper_search.TOKEN.fullmatch(token):
            raise RuntimeError("GitHub token in environment contains invalid characters")
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    deadline = time.monotonic() + _PR_QUERY_TIMEOUT_S
    opener = urllib.request.build_opener(paper_search._RefuseRedirect, *data_tables._make_deadline_handlers(deadline))
    try:
        with opener.open(req, timeout=_PR_QUERY_TIMEOUT_S) as resp:
            body = data_tables._stream_read_bounded(
                resp,
                paper_search.MAX_RESPONSE_BYTES,
                "GitHub search API response",
                deadline=deadline,
            )
    except urllib.error.HTTPError as exc:
        limit = " (rate limit exceeded)" if exc.code in (403, 429) else ""
        raise RuntimeError(f"GitHub search API answered HTTP {exc.code}{limit}") from exc
    except data_tables.HostileInputError as exc:
        raise RuntimeError("GitHub search API response exceeded size limit") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise RuntimeError(f"GitHub search API unreachable: {type(exc).__name__}: {exc}") from exc
    if len(body) > paper_search.MAX_RESPONSE_BYTES:
        raise RuntimeError("GitHub search API response exceeded size limit")
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise RuntimeError("GitHub search API returned invalid JSON") from exc
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise RuntimeError("GitHub search API returned unexpected JSON shape")
    if payload.get("incomplete_results") is True:
        raise RuntimeError(
            f"GitHub search API returned incomplete_results=true for {pmcid} (total_count={payload.get('total_count')!r})"
        )
    total_count = payload.get("total_count")
    if isinstance(total_count, int) and not isinstance(total_count, bool) and total_count > len(items):
        raise RuntimeError(
            f"GitHub search API response truncated for {pmcid}: received {len(items)} of total_count={total_count}"
        )
    normalized: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        pr_meta = item.get("pull_request") if isinstance(item.get("pull_request"), dict) else {}
        merged_at = pr_meta.get("merged_at")
        raw_state = str(item.get("state") or "").upper()
        state = "MERGED" if merged_at else raw_state
        normalized.append(
            {
                "number": item.get("number"),
                "url": item.get("html_url") or "",
                "state": state,
                "isDraft": bool(item.get("draft", False)),
                "title": item.get("title") or "",
                "headRefName": "",
                "updatedAt": item.get("updated_at"),
                "mergedAt": merged_at,
                "closedAt": item.get("closed_at"),
                "body": item.get("body") or "",
            }
        )
    return normalized


def _format_pr_record(item: dict[str, Any]) -> dict[str, Any]:
    state = str(item.get("state") or "").upper()
    if item.get("mergedAt"):
        state = "MERGED"
    is_draft = bool(item.get("isDraft", False))
    status_label = "merged" if state == "MERGED" else ("open (draft)" if state == "OPEN" and is_draft else state.lower())
    body = item.get("body") if isinstance(item.get("body"), str) else ""
    declined = bool(re.search(r"(?i)\b(?:declined|blocked:)", body))
    return {
        "number": item.get("number"),
        "url": str(item.get("url") or ""),
        "state": state,
        "status": status_label,
        "is_draft": is_draft,
        "title": str(item.get("title") or ""),
        "updated_at": item.get("updatedAt"),
        "merged_at": item.get("mergedAt"),
        "closed_at": item.get("closedAt"),
        "has_blocked_or_declined_note": declined,
    }


def _describe_prs(records: list[dict[str, Any]]) -> str:
    parts = []
    for rec in records:
        num = f"#{rec['number']}" if rec.get("number") is not None else "#?"
        parts.append(f"{num} [{rec['status']}] {rec['title']!r} ({rec['url']})")
    return "; ".join(parts)


def check_pr_claims(
    pmcid: str,
    *,
    papers_root: str | Path = "papers",
    repo: str = paper_search.UPSTREAM_REPO,
    query_gh: Callable[[str, str], list[dict[str, Any]]] | None = None,
    query_api: Callable[[str, str], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Verify ``pmcid`` is not already entered locally, merged, or claimed by an open PR."""
    validate_pmcid(pmcid)
    try:
        clean_repo = submit.validate_repo(repo)
    except submit.SubmitError as exc:
        raise PrepRefusedError(str(exc)) from exc

    warnings: list[str] = []
    exclusions: list[dict[str, str]] = []
    papers_path = Path(papers_root)
    if papers_path.is_dir():
        direct_yaml = papers_path / pmcid[:7] / pmcid / "paper.yaml"
        if os.path.lexists(direct_yaml):
            raise PaperClaimedError(f"{pmcid} is already entered locally at {direct_yaml}")
        try:
            entered = paper_search.entered_ids(papers_path)
        except paper_search.SearchError as exc:
            raise PrepRefusedError(f"cannot scan local papers folder {papers_path}: {exc}") from exc
        if ("pmcid", pmcid) in entered:
            raise PaperClaimedError(f"{pmcid} is already entered locally under {papers_path}")
    else:
        msg = f"local papers root not found ({papers_path}); checked upstream PRs only"
        warnings.append(msg)
        exclusions.append({"stage": "local_papers_check", "item": str(papers_path), "reason": msg})

    gh_fn = query_gh or _query_prs_via_gh
    api_fn = query_api or _query_prs_via_github_api
    method = "gh"
    gh_err: str | None = None
    try:
        raw_prs = gh_fn(pmcid, clean_repo)
    except (FileNotFoundError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        gh_err = str(exc)
        method = "github_api"
        try:
            raw_prs = api_fn(pmcid, clean_repo)
        except (RuntimeError, OSError, urllib.error.URLError, http.client.HTTPException, ValueError) as api_exc:
            raise PrepFetchError(
                f"PR claim check failed for {pmcid} on {clean_repo} (gh: {gh_err}; GitHub API: {api_exc}); "
                "pass --skip-pr-check only if you intentionally want to bypass PR claim checking"
            ) from api_exc

    matched = [_format_pr_record(item) for item in raw_prs if _pr_matches_pmcid(item, pmcid)]
    merged_prs = [r for r in matched if r["state"] == "MERGED"]
    open_prs = [r for r in matched if r["state"] == "OPEN"]
    closed_prs = [r for r in matched if r["state"] == "CLOSED"]

    if merged_prs:
        raise PaperClaimedError(f"{pmcid} is already merged on {clean_repo}: {_describe_prs(merged_prs)}")
    if open_prs:
        raise PaperClaimedError(f"{pmcid} is already claimed by an open PR on {clean_repo}: {_describe_prs(open_prs)}")
    if method == "gh" and len(raw_prs) >= _PR_SEARCH_LIMIT:
        raise PrepFetchError(
            f"PR claim check via gh for {pmcid} on {clean_repo} returned {len(raw_prs)} pull requests "
            f"(page cap {_PR_SEARCH_LIMIT}); results may be truncated and an open or merged claim could be missed"
        )
    if closed_prs:
        warnings.append(f"{pmcid} has closed unmerged PR(s) on {clean_repo}: {_describe_prs(closed_prs)}")

    return {
        "skipped": False,
        "local_entered": False,
        "repo": clean_repo,
        "method": method,
        "open_prs": open_prs,
        "merged_prs": merged_prs,
        "closed_prs": closed_prs,
        "warnings": warnings,
        "exclusions": exclusions,
    }


def _mirror_xml_article(pmcid: str) -> XmlArticle | None:
    versions = paper_text._mirror_versions(pmcid)
    if not versions:
        return None
    version = versions[-1]
    base = f"{paper_text.MIRROR}/{pmcid}.{version}/{pmcid}.{version}"
    meta = json.loads(paper_text._http_get(f"{base}.json"))
    if not isinstance(meta, dict) or meta.get("pmcid") != pmcid or meta.get("version") != version:
        raise paper_text._MirrorFault(f"{base}.json does not describe {pmcid} version {version}")
    code = meta.get("license_code")
    if code is not None and not isinstance(code, str):
        raise paper_text._MirrorFault(f"{base}.json has a license_code that is not text")
    expected = re.search(r"[?&]md5=([0-9a-f]{32})(?![0-9a-f])", str(meta.get("xml_url")))
    if expected is None:
        raise paper_text._MirrorFault(f"{base}.json states no md5 for the XML")
    xml_bytes = paper_text._http_get(f"{base}.xml")
    if hashlib.md5(xml_bytes).hexdigest() != expected[1]:
        raise paper_text._MirrorFault(f"{base}.xml does not match the md5 in the JSON")
    text = paper_text.jats_to_text(xml_bytes)
    if not text.strip():
        raise paper_text._MirrorFault(f"{base}.xml holds an article with no text")
    return XmlArticle(
        xml=xml_bytes,
        text=text,
        ids=paper_text.article_ids(xml_bytes),
        source=f"pmc-mirror:{pmcid}.{version}",
        cc_urls=paper_text.article_cc_urls(xml_bytes),
        licence_code=code,
        mirror_version=version,
        mirror_meta=meta,
    )


def _europepmc_xml_article(pmcid: str) -> XmlArticle:
    url = f"{paper_text.REST}/{pmcid}/fullTextXML"
    last: Exception | None = None
    for attempt in range(paper_text.TRIES):
        if attempt:
            time.sleep(paper_text.PAUSE_SECONDS)
        try:
            xml_bytes = paper_text._http_get(url)
            text = paper_text.jats_to_text(xml_bytes)
            ids = paper_text.article_ids(xml_bytes)
            cc_urls = paper_text.article_cc_urls(xml_bytes)
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise paper_text.NoFullText(f"{pmcid}: Europe PMC has no full text for this paper") from exc
            last = exc
        except (OSError, http.client.HTTPException, ET.ParseError) as exc:
            last = exc
    else:
        raise paper_text.PaperTextError(
            f"{pmcid}: fetch failed after {paper_text.TRIES} tries; last failure: {type(last).__name__}: {last}"
        ) from last
    if not text.strip():
        raise paper_text.NoFullText(f"{pmcid}: Europe PMC returned an article with no text")
    return XmlArticle(
        xml=xml_bytes,
        text=text,
        ids=ids,
        source=paper_text.EPMC_SOURCE,
        cc_urls=cc_urls,
        licence_code=None,
        mirror_version=None,
        mirror_meta=None,
    )


def fetch_article_xml(pmcid: str) -> XmlArticle:
    """Fetch authoritative JATS XML and converted text using the same source order as ``a4b.paper_text``."""
    validate_pmcid(pmcid)
    try:
        mirrored = paper_text._tries(lambda: _mirror_xml_article(pmcid), f"{pmcid}: the PMC mirror failed")
        article = mirrored if mirrored is not None else _europepmc_xml_article(pmcid)
    except paper_text.PaperTextError as exc:
        raise PrepFetchError(str(exc)) from exc
    stated_pmcid = article.ids.get("pmcid")
    if stated_pmcid is not None and stated_pmcid != pmcid:
        raise PrepFetchError(f"{pmcid}: fetched JATS XML declares pmcid {stated_pmcid!r}, refusing mismatch")
    return article


def _format_cc_short_id(url: str) -> str | None:
    match = _CC_URL_VERSIONED_RE.search(url.strip())
    if not match:
        return None
    lic_part, zero_part, version = match.group(1), match.group(2), match.group(3)
    if zero_part:
        return f"CC0-{version}" if version else "CC0"
    short = f"CC-{lic_part.upper()}"
    return f"{short}-{version}" if version else short


def _extract_pub_year(root: ET.Element) -> int | None:
    candidates: list[tuple[int, int]] = []
    for pub_date in root.findall("./front/article-meta/pub-date"):
        kind = (pub_date.get("pub-type") or pub_date.get("date-type") or "").strip().lower()
        priority = _PUB_DATE_PRIORITY.get(kind, 2)
        year_el = pub_date.find("year")
        if year_el is None:
            continue
        raw = paper_text._text_of(year_el)
        match = _YEAR_RE.search(raw)
        if match:
            year_val = int(match.group(1))
            if 1900 <= year_val <= 2100:
                candidates.append((priority, year_val))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def _clean_single_line(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = "".join(" " if is_forbidden_char(ch) else ch for ch in text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or None


def extract_jats_metadata(
    xml_bytes: bytes,
    *,
    pmcid: str,
    source: str,
    mirror_licence_code: str | None = None,
    epmc_licence_fn: Callable[[str], str | None] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Extract verified bibliographic metadata and conservative draft licence/access_status from JATS XML."""
    root = ET.fromstring(xml_bytes)
    ids = paper_text.article_ids(xml_bytes)
    cc_urls = paper_text.article_cc_urls(xml_bytes)
    warnings: list[str] = []

    title_el = root.find("./front/article-meta/title-group/article-title")
    title = _clean_single_line(paper_text._text_of(title_el)) if title_el is not None else None
    if not title:
        warnings.append(f"{pmcid}: JATS XML has no <article-title>; fill title manually in paper.yaml")

    journal_el = root.find("./front/journal-meta/journal-title-group/journal-title")
    if journal_el is None:
        journal_el = root.find("./front/journal-meta/journal-title")
    journal = _clean_single_line(paper_text._text_of(journal_el)) if journal_el is not None else None
    if not journal:
        warnings.append(f"{pmcid}: JATS XML has no <journal-title>")

    year = _extract_pub_year(root)
    if year is None:
        warnings.append(f"{pmcid}: JATS XML has no parseable <pub-date>/<year>; fill year manually in paper.yaml")

    origin_licence: str | None = mirror_licence_code
    if source == paper_text.EPMC_SOURCE and origin_licence is None:
        lic_fn = epmc_licence_fn or paper_search.fetch_epmc_licence
        try:
            origin_licence = lic_fn(pmcid)
        except (paper_search.SearchError, OSError, urllib.error.URLError, http.client.HTTPException, ValueError) as exc:
            warnings.append(
                f"{pmcid}: Europe PMC licence lookup failed ({exc}); defaulting draft access_status to "
                f"{paper_check_v02.FREE_TO_READ_NO_REUSE!r}"
            )
            origin_licence = None

    veto_urls = [
        url
        for url in cc_urls
        if (name := paper_search.cc_licence_name(url)) is not None and name not in paper_search.QUOTE_STORE_LICENCES
    ]

    licence_str: str | None = None
    if veto_urls:
        licence_str = _format_cc_short_id(veto_urls[0]) or veto_urls[0]
    elif origin_licence:
        origin_cc = paper_search.cc_licence_name(origin_licence)
        matching_url = next((u for u in cc_urls if paper_search.cc_licence_name(u) == origin_cc), None) if origin_cc else None
        if matching_url:
            licence_str = _format_cc_short_id(matching_url) or _clean_single_line(origin_licence)
        else:
            licence_str = _clean_single_line(origin_licence)
    elif cc_urls:
        licence_str = _format_cc_short_id(cc_urls[0]) or cc_urls[0]

    origin_reuse = paper_search.reuse_licence(origin_licence)
    draft_reuse = paper_search.reuse_licence(licence_str)
    if origin_reuse is not None and not veto_urls and draft_reuse == origin_reuse:
        access_status = paper_check_v02.OPEN_ACCESS
    else:
        access_status = paper_check_v02.FREE_TO_READ_NO_REUSE
        if origin_licence is None:
            warnings.append(
                f"{pmcid}: no authoritative reuse licence confirmed; draft access_status set to "
                f"{paper_check_v02.FREE_TO_READ_NO_REUSE!r} (verify with a4b check-paper --verify-licence)"
            )

    meta = {
        "pmcid": pmcid,
        "pmid": _clean_single_line(ids.get("pmid")),
        "doi": _clean_single_line(ids.get("doi")),
        "title": title,
        "year": year,
        "journal": journal,
        "licence": licence_str,
        "access_status": access_status,
        "cc_urls": cc_urls,
        "origin_licence": origin_licence,
    }
    return meta, warnings


def _read_webp_dimensions(src_path: Path) -> tuple[int, int]:
    """Parse WebP header (VP8, VP8L, or VP8X) with stdlib only and return ``(width, height)``."""
    with open(src_path, "rb") as handle:
        hdr = handle.read(30)
    if len(hdr) < 25 or hdr[:4] != b"RIFF" or hdr[8:12] != b"WEBP":
        raise ValueError(f"{src_path.name}: not a valid WebP file")
    chunk = hdr[12:16]
    if chunk == b"VP8X":
        if len(hdr) < 30:
            raise ValueError(f"{src_path.name}: truncated VP8X WebP header")
        width = int.from_bytes(hdr[24:27], "little") + 1
        height = int.from_bytes(hdr[27:30], "little") + 1
    elif chunk == b"VP8L":
        if hdr[20] != 0x2F:
            raise ValueError(f"{src_path.name}: invalid VP8L WebP signature")
        bits = struct.unpack("<I", hdr[21:25])[0]
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
    elif chunk == b"VP8 ":
        if len(hdr) < 30 or hdr[23:26] != b"\x9d\x01\x2a":
            raise ValueError(f"{src_path.name}: invalid VP8 WebP keyframe header")
        width = struct.unpack("<H", hdr[26:28])[0] & 0x3FFF
        height = struct.unpack("<H", hdr[28:30])[0] & 0x3FFF
    else:
        raise ValueError(f"{src_path.name}: unsupported WebP chunk {chunk!r}")
    if width <= 0 or height <= 0:
        raise ValueError(f"{src_path.name}: invalid WebP dimensions {width}x{height}")
    return width, height


def _convert_webp_to_png(src_path: Path, dst_path: Path, stage_dir: Path) -> None:
    """Convert a ``.webp`` figure to ``.png`` atomically using Pillow, ``dwebp``, or ``sips``."""
    _assert_safe_output_file(dst_path, stage_dir)
    width, height = _read_webp_dimensions(src_path)
    if width * height > MAX_FIGURE_PIXELS:
        raise ValueError(
            f"figure dimensions {width}x{height} ({width * height} pixels) exceed cap of {MAX_FIGURE_PIXELS}"
        )
    fd, tmp_name = tempfile.mkstemp(dir=dst_path.parent, prefix=f".{dst_path.stem}.", suffix=".png.tmp")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        try:
            from PIL import Image
        except ImportError:
            Image = None  # type: ignore[assignment]

        if Image is not None:
            prev_max = Image.MAX_IMAGE_PIXELS
            Image.MAX_IMAGE_PIXELS = MAX_FIGURE_PIXELS
            try:
                with Image.open(src_path, formats=["WEBP"]) as img:
                    img_w, img_h = img.size
                    if img_w * img_h > MAX_FIGURE_PIXELS:
                        raise ValueError(
                            f"figure dimensions {img_w}x{img_h} ({img_w * img_h} pixels) exceed cap of {MAX_FIGURE_PIXELS}"
                        )
                    img.load()
                    img.save(tmp_path, format="PNG")
            except Image.DecompressionBombError as exc:
                raise ValueError(f"figure exceeds pixel cap of {MAX_FIGURE_PIXELS}: {exc}") from exc
            finally:
                Image.MAX_IMAGE_PIXELS = prev_max
            os.replace(tmp_path, dst_path)
            return

        dwebp_bin = shutil.which("dwebp")
        if dwebp_bin:
            proc = subprocess.run(
                [dwebp_bin, str(src_path), "-o", str(tmp_path)],
                capture_output=True,
                text=True,
                timeout=_CONVERT_TIMEOUT_S,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"dwebp failed: {(proc.stderr or proc.stdout).strip()}")
            os.replace(tmp_path, dst_path)
            return

        sips_bin = shutil.which("sips") if sys.platform == "darwin" else None
        if sips_bin:
            proc = subprocess.run(
                [sips_bin, "-s", "format", "png", str(src_path), "--out", str(tmp_path)],
                capture_output=True,
                text=True,
                timeout=_CONVERT_TIMEOUT_S,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"sips failed: {(proc.stderr or proc.stdout).strip()}")
            os.replace(tmp_path, dst_path)
            return

        raise RuntimeError("no WebP converter available (install Pillow or dwebp)")
    finally:
        tmp_path.unlink(missing_ok=True)


def stage_figures(
    pmcid: str,
    figures_dir: Path,
    stage_dir: Path,
    *,
    fetch_figures_fn: Callable[[str, Path], dict[str, Any]] | None = None,
    convert_webp_fn: Callable[[Path, Path, Path], None] | None = None,
) -> tuple[dict[str, Any], list[str], list[dict[str, str]]]:
    """Download figures via ``figures.fetch_figures`` and convert ``.webp`` files to ``.png``."""
    warnings: list[str] = []
    exclusions: list[dict[str, str]] = []
    fetcher = fetch_figures_fn or figures.fetch_figures
    converter = convert_webp_fn or _convert_webp_to_png

    try:
        index = fetcher(pmcid, figures_dir)
    except figures.FigureRefused as exc:
        msg = str(exc)
        warnings.append(f"figures refused: {msg}")
        exclusions.append({"stage": "figures", "item": pmcid, "reason": f"refused: {msg}"})
        return (
            {
                "status": "refused",
                "error": msg,
                "figure_count": 0,
                "downloaded_files": [],
                "converted_pngs": [],
                "failed_conversions": [],
                "figures": [],
                "licence": None,
                "licence_permits_reuse": False,
            },
            warnings,
            exclusions,
        )
    except (figures.FigureError, ValueError, OSError) as exc:
        msg = str(exc)
        warnings.append(f"figures fetch failed: {msg}")
        exclusions.append({"stage": "figures", "item": pmcid, "reason": f"fetch_error: {msg}"})
        return (
            {
                "status": "error",
                "error": msg,
                "figure_count": 0,
                "downloaded_files": [],
                "converted_pngs": [],
                "failed_conversions": [],
                "figures": [],
                "licence": None,
                "licence_permits_reuse": False,
            },
            warnings,
            exclusions,
        )

    fig_entries = index.get("figures") if isinstance(index.get("figures"), list) else []
    downloaded_files = list(dict.fromkeys(n for fig in fig_entries for n in fig.get("files", [])))
    converted_pngs: list[dict[str, str]] = []
    failed_conversions: list[dict[str, str]] = []

    downloaded_lower = {n.lower() for n in downloaded_files}
    for name in downloaded_files:
        src_path = figures_dir / name
        if src_path.suffix.lower() != ".webp":
            continue
        dst_path = src_path.with_suffix(".png")
        if dst_path.name.lower() in downloaded_lower:
            reason = f"target PNG {dst_path.name} already provided in figure package; skipping webp conversion"
            warnings.append(f"figure webp->png skipped for {name}: {reason}")
            exclusions.append({"stage": "figures_webp_convert", "item": name, "reason": reason})
            continue
        try:
            if not src_path.is_file():
                raise FileNotFoundError(f"downloaded figure missing: {src_path}")
            converter(src_path, dst_path, stage_dir)
            converted_pngs.append({"source": name, "output": dst_path.name})
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            reason = f"{type(exc).__name__}: {exc}"
            failed_conversions.append({"source": name, "reason": reason})
            warnings.append(f"figure webp->png conversion failed for {name}: {reason}")
            exclusions.append({"stage": "figures_webp_convert", "item": name, "reason": reason})

    licence_permits_reuse = bool(index.get("licence_permits_reuse", False))
    if downloaded_files and not licence_permits_reuse:
        warnings.append(
            f"the licence of {pmcid} ({index.get('licence')}) does not permit reuse; downloaded figure files are for "
            "reading only and must not be copied into the repository or shared."
        )

    status = "ok" if not failed_conversions else "partial"
    summary = {
        "status": status,
        "error": None,
        "figure_count": len(fig_entries),
        "downloaded_files": downloaded_files,
        "converted_pngs": converted_pngs,
        "failed_conversions": failed_conversions,
        "figures": fig_entries,
        "licence": index.get("licence"),
        "licence_permits_reuse": licence_permits_reuse,
    }
    return summary, warnings, exclusions


def _extract_xml_supplement_entries(root: ET.Element, pmcid: str) -> list[dict[str, Any]]:
    """List JATS supplementary-material/media elements verified against ``data_tables._extract_xml_sources``."""
    verified_basenames, _ = data_tables._extract_xml_sources(root)
    entries_by_name: dict[str, dict[str, Any]] = {}
    citable_uri = data_tables.epmc_supplement_uri(pmcid)

    stack: list[ET.Element] = [root]
    while stack:
        elem = stack.pop()
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag in _XML_SKIP_TAGS:
            continue
        if tag in _SUPP_TAGS:
            label_el = elem.find("label")
            caption_el = elem.find("caption")
            label = _clean_single_line(paper_text._text_of(label_el)) if label_el is not None else None
            caption = _clean_single_line(paper_text._text_of(caption_el)) if caption_el is not None else None
            mimetype = elem.attrib.get("mimetype")
            mime_subtype = elem.attrib.get("mime-subtype")
            mime = f"{mimetype}/{mime_subtype}" if mimetype and mime_subtype else mimetype
            for hk in _HREF_KEYS:
                href = elem.attrib.get(hk)
                if not href:
                    continue
                raw_name = urllib.parse.unquote(Path(urllib.parse.urlparse(href.strip()).path).name)
                if raw_name in verified_basenames and raw_name not in entries_by_name:
                    entries_by_name[raw_name] = {
                        "filename": raw_name,
                        "label": label,
                        "caption": caption,
                        "mimetype": mime,
                        "citable_uri": citable_uri,
                    }
        for child in reversed(list(elem)):
            stack.append(child)

    for name in sorted(verified_basenames):
        if name not in entries_by_name:
            entries_by_name[name] = {
                "filename": name,
                "label": None,
                "caption": None,
                "mimetype": None,
                "citable_uri": citable_uri,
            }
    return [entries_by_name[name] for name in sorted(entries_by_name)]


def _inspect_supplement_zip(zip_bytes: bytes, xml_names: set[str]) -> list[dict[str, Any]]:
    """List members of a Europe PMC supplement ZIP with the same hostile-input guards as ``data_tables``."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise data_tables.HostileInputError(f"Corrupt supplement package: {exc}") from exc
    with zf:
        infos = zf.infolist()
        if len(infos) > data_tables.MAX_SUPPLEMENT_MEMBERS:
            raise data_tables.HostileInputError(
                f"Supplement package has {len(infos)} members, exceeding cap of {data_tables.MAX_SUPPLEMENT_MEMBERS}"
            )
        if sum(i.file_size for i in infos) > data_tables.MAX_SUPPLEMENT_TOTAL_BYTES:
            raise data_tables.HostileInputError(
                f"Supplement package declares more than {data_tables.MAX_SUPPLEMENT_TOTAL_BYTES} uncompressed bytes"
            )
        members: list[dict[str, Any]] = []
        for info in infos:
            data_tables._check_zip_member_name(info.filename)
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise data_tables.HostileInputError(f"Supplement package contains symlink member: {info.filename!r}")
            if info.is_dir():
                continue
            members.append(
                {
                    "filename": info.filename,
                    "size_bytes": info.file_size,
                    "compressed_bytes": info.compress_size,
                    "in_xml": info.filename in xml_names,
                }
            )
    return members


def _mirror_non_figure_media(
    pmcid: str,
    mirror_version: int | None,
    mirror_meta: dict[str, Any] | None,
    figure_files: set[str],
) -> tuple[list[dict[str, Any]], str | None]:
    if mirror_version is None or not isinstance(mirror_meta, dict):
        return [], None
    prefix = f"s3://{figures.BUCKET}/{pmcid}.{mirror_version}/"
    try:
        media = figures._media(mirror_meta, prefix, "media_urls")
    except figures.FigureError as exc:
        return [], f"mirror media_urls inventory skipped due to malformed metadata: {exc}"
    items: list[dict[str, Any]] = []
    for name in sorted(media):
        if name in figure_files:
            continue
        source_uri = f"{data_tables.PMC_MIRROR_BASE}/{pmcid}.{mirror_version}/{name}"
        items.append(
            {
                "filename": name,
                "md5": media[name],
                "source_uri": source_uri,
                "gate_citable": data_tables.source_uri_is_gate_citable(source_uri, pmcid, name),
            }
        )
    return items, None


def probe_supplements(
    pmcid: str,
    xml_bytes: bytes,
    *,
    mirror_version: int | None = None,
    mirror_meta: dict[str, Any] | None = None,
    figure_files: set[str] | None = None,
    fetch_zip_fn: Callable[[str], bytes] | None = None,
) -> tuple[dict[str, Any], list[str], list[dict[str, str]]]:
    """Probe JATS XML, PMC mirror metadata, and Europe PMC supplementaryFiles ZIP."""
    warnings: list[str] = []
    exclusions: list[dict[str, str]] = []
    root = ET.fromstring(xml_bytes)
    xml_supplements = _extract_xml_supplement_entries(root, pmcid)
    xml_names = {entry["filename"] for entry in xml_supplements}
    mirror_media, mirror_media_err = _mirror_non_figure_media(pmcid, mirror_version, mirror_meta, figure_files or set())
    if mirror_media_err is not None:
        warnings.append(mirror_media_err)
        exclusions.append({"stage": "mirror_media", "item": pmcid, "reason": mirror_media_err})
    epmc_uri = data_tables.epmc_supplement_uri(pmcid)

    zip_fetcher = fetch_zip_fn or data_tables.fetch_epmc_supplement_zip
    epmc_zip_status = "ok"
    epmc_zip_error: str | None = None
    epmc_members: list[dict[str, Any]] = []
    try:
        zip_bytes = zip_fetcher(pmcid)
        epmc_members = _inspect_supplement_zip(zip_bytes, xml_names)
    except data_tables.DataTableError as exc:
        msg = str(exc)
        if "HTTP 404" in msg:
            epmc_zip_status = "not_found"
            epmc_zip_error = msg
            if xml_supplements:
                reason = (
                    f"supplements: JATS XML names {len(xml_supplements)} supplement(s), "
                    f"but Europe PMC supplementaryFiles returned 404 ({msg})"
                )
                warnings.append(reason)
                exclusions.append({"stage": "supplements", "item": pmcid, "reason": reason})
        else:
            epmc_zip_status = "error"
            epmc_zip_error = msg
            warnings.append(f"supplements probe failed: {msg}")
            exclusions.append({"stage": "supplements", "item": pmcid, "reason": msg})
    except (data_tables.SourceVerificationUnavailable, data_tables.HostileInputError, zipfile.BadZipFile, OSError, ValueError) as exc:
        msg = f"{type(exc).__name__}: {exc}"
        epmc_zip_status = "error"
        epmc_zip_error = msg
        warnings.append(f"supplements probe failed: {msg}")
        exclusions.append({"stage": "supplements", "item": pmcid, "reason": msg})

    payload = {
        "pmcid": pmcid,
        "epmc_supplement_uri": epmc_uri,
        "xml_supplements": xml_supplements,
        "epmc_zip": {
            "status": epmc_zip_status,
            "error": epmc_zip_error,
            "members": epmc_members,
        },
        "mirror_non_figure_media": mirror_media,
        "mirror_media_error": mirror_media_err,
        "warnings": list(warnings),
    }
    return payload, warnings, exclusions


def read_registry_version(repo_root: Path) -> str:
    """Read ``registry_version`` from ``registry/seed_terms.yaml``; fail loudly if absent."""
    seed_path = repo_root / "registry" / "seed_terms.yaml"
    if not seed_path.is_file():
        raise PrepRefusedError(f"missing {seed_path}; cannot determine registry_version")
    try:
        doc = yaml.load(seed_path.read_text(encoding="utf-8"), Loader=BoundedSafeLoader)
    except (OSError, yaml.YAMLError, ValueError) as exc:
        raise PrepRefusedError(f"cannot read {seed_path}: {exc}") from exc
    version = doc.get("registry_version") if isinstance(doc, dict) else None
    if not isinstance(version, str) or not version.strip():
        raise PrepRefusedError(f"{seed_path}: missing non-empty registry_version")
    return version.strip()


def _yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def render_paper_draft_yaml(metadata: dict[str, Any], registry_version: str) -> str:
    """Render format-0.4 starter ``paper_draft.yaml`` with explicit placeholders for judgment fields."""
    lines = [
        "# Starter paper.yaml staged by `a4b prep-paper`.",
        "# Scientific judgment fields (kind here; models_disease, contexts, claims in experiments.yaml/claims.yaml)",
        "# are left as placeholders. Verify licence and entry with: a4b check-paper --verify-licence",
        f"schema_version: {_yaml_scalar(paper_check_v02.NEWEST)}",
        f"registry_version: {_yaml_scalar(registry_version)}",
        f"paper_id: {_yaml_scalar(metadata['pmcid'])}",
        'kind: "TODO_CHOOSE_PAPER_KIND"  # research | method_or_resource | review | meta_analysis | case_report',
        f"pmid: {_yaml_scalar(metadata.get('pmid'))}",
        f"pmcid: {_yaml_scalar(metadata['pmcid'])}",
        f"doi: {_yaml_scalar(metadata.get('doi'))}",
        f"title: {_yaml_scalar(metadata.get('title'))}" + ("" if metadata.get("title") else "  # TODO: fill article title"),
        f"year: {_yaml_scalar(metadata.get('year'))}",
        f"journal: {_yaml_scalar(metadata.get('journal'))}",
        f"access_status: {_yaml_scalar(metadata['access_status'])}  # draft; verify with a4b check-paper --verify-licence",
        f"license: {_yaml_scalar(metadata.get('licence'))}",
        "retracted: null  # TODO: verify not retracted and set false",
        "provenance:",
        "  contributor: null  # TODO: fill your GitHub login",
        "  agent: null  # TODO: fill agent tool name",
        "  model: null  # TODO: fill exact model name",
    ]
    return "\n".join(lines) + "\n"


def render_pr_body(
    pmcid: str,
    repo_root: Path,
    *,
    playbook_prov: dict[str, Any] | None = None,
) -> str:
    """Render starter ``pr_body.md`` matching ``.github/pull_request_template.md`` with playbook provenance."""
    template_path = repo_root / ".github" / "pull_request_template.md"
    if template_path.is_file():
        template = template_path.read_text(encoding="utf-8")
    else:
        template = _FALLBACK_PR_TEMPLATE
    prov = (
        playbook_prov
        if playbook_prov is not None
        else playbooks.safe_playbook_provenance("curate", repo_root=repo_root)
    )
    playbook_line = f"Playbook: {prov['formatted']}"
    body = template.replace("Paper: PMC<id>", f"Paper: {pmcid}", 1)
    if "Model: <model>" in body:
        body = body.replace("Model: <model>", f"Model: <model>\n{playbook_line}", 1)
    else:
        body = body.replace(f"Paper: {pmcid}", f"Paper: {pmcid}\n{playbook_line}", 1)
    if not body.endswith("\n"):
        body += "\n"
    return body


def write_paper_yaml_if_absent(pmcid: str, papers_root: str | Path, content: str) -> Path:
    """Write ``<papers_root>/<shard>/<PMCID>/paper.yaml`` strictly without overwriting an existing file."""
    validate_pmcid(pmcid)
    raw_root = os.fspath(papers_root) if isinstance(papers_root, (str, Path)) else ""
    if not isinstance(raw_root, str) or not raw_root.strip():
        raise PrepRefusedError("--papers-root must name a folder")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_root):
        raise PrepRefusedError("--papers-root contains control characters")
    root = Path(raw_root)
    _refuse_symlink_leaf(root, str(root))
    if not root.is_dir():
        raise PrepRefusedError(f"{root}: papers root folder does not exist")
    shard_dir = root / pmcid[:7]
    entry_dir = shard_dir / pmcid
    target = entry_dir / "paper.yaml"

    for path in (shard_dir, entry_dir, target):
        _refuse_symlink_leaf(path, str(path))
    if os.path.lexists(shard_dir) and not shard_dir.is_dir():
        raise PrepRefusedError(f"{shard_dir}: shard path exists and is not a folder")
    if os.path.lexists(entry_dir) and not entry_dir.is_dir():
        raise PrepRefusedError(f"{entry_dir}: paper folder path exists and is not a folder")
    if os.path.lexists(target):
        raise PrepRefusedError(f"{target}: already exists; refusing to overwrite existing paper.yaml")

    entry_dir.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        with open(target, "x", encoding="utf-8", newline="\n") as handle:
            created = True
            handle.write(content)
    except FileExistsError as exc:
        raise PrepRefusedError(f"{target}: already exists; refusing to overwrite existing paper.yaml") from exc
    except BaseException:
        if created:
            target.unlink(missing_ok=True)
        raise
    return target


def prep_paper(
    pmcid: str,
    out_dir: str | Path,
    *,
    papers_root: str | Path = "papers",
    repo: str = paper_search.UPSTREAM_REPO,
    skip_pr_check: bool = False,
    write_paper_yaml: bool = False,
    repo_root: str | Path | None = None,
    fetch_xml_fn: Callable[[str], XmlArticle] | None = None,
    epmc_licence_fn: Callable[[str], str | None] | None = None,
    fetch_figures_fn: Callable[[str, Path], dict[str, Any]] | None = None,
    convert_webp_fn: Callable[[Path, Path, Path], None] | None = None,
    fetch_supplement_zip_fn: Callable[[str], bytes] | None = None,
    query_gh_fn: Callable[[str, str], list[dict[str, Any]]] | None = None,
    query_api_fn: Callable[[str, str], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Mechanically stage a paper into ``<out_dir>/<PMCID>/`` outside any git repository."""
    pmcid = validate_pmcid(pmcid)
    stage_dir = validate_scratch_out(out_dir, pmcid)
    resolved_repo_root = Path(repo_root).resolve() if repo_root is not None else find_repo_root()
    registry_version = read_registry_version(resolved_repo_root)

    warnings: list[str] = []
    exclusions: list[dict[str, str]] = []

    if skip_pr_check:
        skip_reason = "PR claim check skipped (--skip-pr-check)"
        pr_check: dict[str, Any] = {
            "skipped": True,
            "local_entered": None,
            "repo": repo,
            "method": None,
            "open_prs": [],
            "merged_prs": [],
            "closed_prs": [],
        }
        warnings.append(skip_reason)
        exclusions.append({"stage": "pr_check", "item": pmcid, "reason": skip_reason})
    else:
        pr_check = check_pr_claims(
            pmcid,
            papers_root=papers_root,
            repo=repo,
            query_gh=query_gh_fn,
            query_api=query_api_fn,
        )
        warnings.extend(pr_check.pop("warnings", []))
        exclusions.extend(pr_check.pop("exclusions", []))

    article = (fetch_xml_fn or fetch_article_xml)(pmcid)
    metadata, meta_warnings = extract_jats_metadata(
        article.xml,
        pmcid=pmcid,
        source=article.source,
        mirror_licence_code=article.licence_code,
        epmc_licence_fn=epmc_licence_fn,
    )
    warnings.extend(meta_warnings)

    stage_dir.mkdir(parents=True, exist_ok=True)
    text_path = stage_dir / "text.txt"
    sentences_path = stage_dir / "sentences.tsv"
    figures_dir = stage_dir / "figures"
    supplements_path = stage_dir / "supplements.json"
    paper_draft_path = stage_dir / "paper_draft.yaml"
    pr_body_path = stage_dir / "pr_body.md"
    summary_path = stage_dir / "prep_summary.json"

    _write_text_atomic(text_path, article.text, stage_dir)
    sentences_tsv = paper_text.format_sentences_tsv(article.text)
    sentence_count = sum(1 for ln in sentences_tsv.split("\n")[1:] if ln)
    _write_text_atomic(sentences_path, sentences_tsv, stage_dir)

    figures_summary, fig_warnings, fig_exclusions = stage_figures(
        pmcid,
        figures_dir,
        stage_dir,
        fetch_figures_fn=fetch_figures_fn,
        convert_webp_fn=convert_webp_fn,
    )
    warnings.extend(fig_warnings)
    exclusions.extend(fig_exclusions)

    supplements_payload, supp_warnings, supp_exclusions = probe_supplements(
        pmcid,
        article.xml,
        mirror_version=article.mirror_version,
        mirror_meta=article.mirror_meta,
        figure_files=set(figures_summary["downloaded_files"]),
        fetch_zip_fn=fetch_supplement_zip_fn,
    )
    warnings.extend(supp_warnings)
    exclusions.extend(supp_exclusions)
    _write_text_atomic(supplements_path, json.dumps(supplements_payload, indent=2) + "\n", stage_dir)

    paper_draft_content = render_paper_draft_yaml(metadata, registry_version)
    _write_text_atomic(paper_draft_path, paper_draft_content, stage_dir)

    playbook_prov = playbooks.safe_playbook_provenance(
        "curate",
        repo_root=resolved_repo_root if repo_root is not None else None,
    )
    pr_body_content = render_pr_body(pmcid, resolved_repo_root, playbook_prov=playbook_prov)
    _write_text_atomic(pr_body_path, pr_body_content, stage_dir)

    summary = {
        "pmcid": pmcid,
        "stage_dir": str(stage_dir),
        "source": article.source,
        "playbook_provenance": playbook_prov,
        "paths": {
            "text": str(text_path),
            "sentences": str(sentences_path),
            "figures_dir": str(figures_dir),
            "supplements": str(supplements_path),
            "paper_draft": str(paper_draft_path),
            "pr_body": str(pr_body_path),
            "summary": str(summary_path),
            "paper_yaml": None,
        },
        "metadata": {
            "schema_version": paper_check_v02.NEWEST,
            "registry_version": registry_version,
            "pmcid": metadata["pmcid"],
            "pmid": metadata["pmid"],
            "doi": metadata["doi"],
            "title": metadata["title"],
            "year": metadata["year"],
            "journal": metadata["journal"],
            "licence": metadata["licence"],
            "access_status": metadata["access_status"],
        },
        "text": {
            "chars": len(article.text),
            "lines": article.text.count("\n"),
            "sentence_count": sentence_count,
        },
        "pr_check": pr_check,
        "figures": figures_summary,
        "supplements": {
            "xml_count": len(supplements_payload["xml_supplements"]),
            "epmc_zip_status": supplements_payload["epmc_zip"]["status"],
            "epmc_zip_member_count": len(supplements_payload["epmc_zip"]["members"]),
            "mirror_media_count": len(supplements_payload["mirror_non_figure_media"]),
            "mirror_media_error": supplements_payload["mirror_media_error"],
            "error": supplements_payload["epmc_zip"]["error"],
        },
        "warnings": warnings,
        "exclusions": exclusions,
    }
    _write_text_atomic(summary_path, json.dumps(summary, indent=2) + "\n", stage_dir)

    if write_paper_yaml:
        summary["paths"]["paper_yaml"] = str(write_paper_yaml_if_absent(pmcid, papers_root, paper_draft_content))
        _write_text_atomic(summary_path, json.dumps(summary, indent=2) + "\n", stage_dir)

    return summary


def emit_cli_notices(summary: dict[str, Any], stream: Any = None) -> None:
    """Write explicit skip/exclusion counts and warnings to stderr so partial staging is never silent."""
    err = sys.stderr if stream is None else stream
    exclusions = summary.get("exclusions") or []
    warnings = summary.get("warnings") or []
    if exclusions:
        print(
            f"prep-paper: {len(exclusions)} skipped/excluded item(s) (staging incomplete):",
            file=err,
        )
        for ex in exclusions:
            print(f"  - [{ex.get('stage')}] {ex.get('item')}: {ex.get('reason')}", file=err)
    for warning in warnings:
        print(f"prep-paper warning: {warning}", file=err)


def format_cli_summary(summary: dict[str, Any]) -> str:
    """Format a concise human-readable staging summary for non-``--json`` CLI output."""
    figs = summary["figures"]
    supps = summary["supplements"]
    pb = (summary.get("playbook_provenance") or {}).get("formatted")
    pb_part = f", playbook={pb}" if pb else ""
    return (
        f"staged {summary['pmcid']} -> {summary['stage_dir']} "
        f"(source={summary['source']}, sentences={summary['text']['sentence_count']}, "
        f"figures={figs['status']}:{len(figs['downloaded_files'])}, "
        f"supplements={supps['epmc_zip_status']}:{supps['epmc_zip_member_count']}, "
        f"exclusions={len(summary['exclusions'])}{pb_part})"
    )


class _PrepUsageExit(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(f"usage exit {code}")
        self.code = code


class _PrepParser(argparse.ArgumentParser):
    def __init__(self, *, want_json: bool, **kwargs: Any) -> None:
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(**kwargs)
        self._want_json = want_json

    def exit(self, status: int = 0, message: str | None = None) -> NoReturn:
        if message:
            sys.stderr.write(message)
        raise _PrepUsageExit(EXIT_USAGE)

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        sys.stderr.write(f"{self.prog}: error: {message}\n")
        if self._want_json:
            print(json.dumps({"status": "failed", "exit_code": EXIT_USAGE, "error": message}, indent=2))
        raise _PrepUsageExit(EXIT_USAGE)


def _emit_cli_error(message: str, exit_code: int, *, want_json: bool) -> int:
    print(f"prep-paper failed: {message}", file=sys.stderr)
    if want_json:
        print(json.dumps({"status": "failed", "exit_code": exit_code, "error": message}, indent=2))
    return exit_code


def cli_main(argv: list[str]) -> int:
    """Entry point for ``a4b prep-paper`` with distinct exit codes and JSON-safe error reporting.

    Exit codes: 0 staged cleanly, 1 refused or I/O error, 2 already entered/claimed/merged,
    3 wrong usage or ``--help``, 4 upstream fetch failed, 5 staged with skipped/excluded items.
    """
    want_json = "--json" in argv
    parser = _PrepParser(
        want_json=want_json,
        prog="a4b prep-paper",
        description="Stage paper text, sentence hashes, figures, supplements, and starter drafts outside any git repository",
        epilog=(
            "Exit codes: 0 staged cleanly, 1 refused or I/O error, 2 already entered/claimed/merged, "
            "3 wrong usage or --help, 4 upstream fetch failed, 5 staged with exclusions."
        ),
    )
    parser.add_argument("pmcid", help="PMC followed by ASCII digits")
    parser.add_argument("--out", required=True, help="Scratch directory outside any git repository")
    parser.add_argument("--papers-root", default="papers", help="Local papers folder (default: papers)")
    parser.add_argument("--repo", default=paper_search.UPSTREAM_REPO, help=f"GitHub OWNER/REPO for PR claim check (default: {paper_search.UPSTREAM_REPO})")
    parser.add_argument("--skip-pr-check", action="store_true", help="Skip local papers/ and GitHub PR claim checks")
    parser.add_argument("--write-paper-yaml", action="store_true", help="Write starter draft to papers/<shard>/<PMCID>/paper.yaml only if absent")
    parser.add_argument("--json", action="store_true", help="Print structured JSON output on stdout")
    try:
        args = parser.parse_args(argv)
    except _PrepUsageExit as exc:
        return exc.code

    try:
        summary = prep_paper(
            args.pmcid,
            args.out,
            papers_root=args.papers_root,
            repo=args.repo,
            skip_pr_check=args.skip_pr_check,
            write_paper_yaml=args.write_paper_yaml,
        )
    except PrepPaperError as exc:
        return _emit_cli_error(str(exc), exc.exit_code, want_json=args.json)
    except OSError as exc:
        return _emit_cli_error(f"{type(exc).__name__}: {exc}", 1, want_json=args.json)

    emit_cli_notices(summary, sys.stderr)
    print(json.dumps(summary, indent=2) if args.json else format_cli_summary(summary))
    return EXIT_INCOMPLETE if summary["exclusions"] else 0
