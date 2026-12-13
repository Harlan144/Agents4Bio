"""KAN-238: Deduplicated, leak-safe term & map-inclusion proposal workflow (`a4b suggest-term`)."""

from __future__ import annotations

from contextlib import redirect_stderr
from dataclasses import dataclass, field
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from typing import Any
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

import yaml

from a4b import catalogue
from a4b.desk_client import _gh_error_line
from a4b.grounding import MAX_ANCHOR_WORDS, word_runs
from a4b.map_sqlite import _load_leak_matcher, _runtime_forbidden_tokens
from a4b.paper_check_v02 import MAX_ENTRY_FILE_BYTES, _AliasUsed, _NoAliasLoader
from a4b.paper_text import (
    CACHE_ENV as TEXT_CACHE_ENV,
    PaperTextError,
    default_cache_dir as default_text_cache_dir,
    fetch_open_access_text,
)
from a4b.registry import CURATED_SYNONYM_BLOCKLIST, Registry, find_repo_root, is_plant_taxon
from a4b.submit import validate_paper_id, validate_repo

USER_AGENT = catalogue.USER_AGENT
GITHUB_API = "https://api.github.com"
_ALLOWED_GITHUB_SCHEMES = ("https",)
UPSTREAM_REPO = "Harlan144/Agents4Bio"
PROPOSAL_LABEL = "term-proposal"
REJECTED_LABELS = frozenset({"term-proposal:rejected", "wontfix"})
MAX_PROPOSALS_PER_ISSUE = 20
MAX_TITLE_CHARS = 240
MAX_ISSUE_BODY_CHARS = 65_536
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_ISSUE_PAGES = 100
REQUEST_TIMEOUT_SECONDS = 30
CACHE_TTL_SECONDS = 15 * 60
OPEN_ACCESS_REUSE = "open_access_reuse"
FREE_TO_READ_NO_REUSE = "free_to_read_no_reuse"
VALID_ACCESS_STATUSES = frozenset({OPEN_ACCESS_REUSE, FREE_TO_READ_NO_REUSE})

PROPOSAL_TYPES = (
    "synonym_or_alias_for_existing_id",
    "new_ontology_term",
    "species_gene_table",
    "map_inclusion_or_tier2_alias",
    "protein_family_or_group",
)

TARGET_KINDS = (
    "chemical",
    "gene",
    "rna",
    "protein",
    "disease",
    "anatomy",
    "cell_type",
    "phenotype",
    "organism",
    "assay",
    "gene_set",
    "pathway_or_process",
    "cellular_component",
    "measured_outcome",
    "exposure",
    "complex",
)

ID_KINDS = frozenset({
    "gene",
    "rna",
    "protein",
    "chemical",
    "disease",
    "anatomy",
    "cell_type",
    "phenotype",
    "organism",
    "gene_set",
})

REGISTRY_TYPE_BY_KIND: dict[str, str] = {
    "gene": "gene",
    "rna": "gene",
    "protein": "gene",
    "chemical": "chemical",
    "disease": "disease",
    "anatomy": "anatomy",
    "cell_type": "cell_type",
    "phenotype": "phenotype",
    "assay": "assay",
}

GENE_KINDS = frozenset({"gene", "rna", "protein"})

COMPARATOR_BLOCKLIST = CURATED_SYNONYM_BLOCKLIST

ALLOWED_ONTOLOGY_HOSTS = frozenset({
    "purl.obolibrary.org",
    "www.ebi.ac.uk",
    "identifiers.org",
    "www.ncbi.nlm.nih.gov",
    "www.informatics.jax.org",
    "rest.ensembl.org",
})

ONTOLOGY_CURIE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^CHEBI:[0-9]+$"),
    re.compile(r"^MONDO:[0-9]{7}$"),
    re.compile(r"^UBERON:[0-9]{7}$"),
    re.compile(r"^CL:[0-9]{7}$"),
    re.compile(r"^MP:[0-9]{7}$"),
    re.compile(r"^OBI:[0-9]{7}$"),
    re.compile(r"^EFO:[0-9]{7}$"),
    re.compile(r"^NCBITaxon:[0-9]+$"),
    re.compile(r"^GO:[0-9]{7}$"),
    re.compile(r"^PO:[0-9]{7}$"),
    re.compile(r"^WBbt:[0-9]{7}$"),
    re.compile(r"^PATO:[0-9]{7}$"),
    re.compile(r"^FPLX:[A-Za-z0-9_.-]+$"),
)

GENE_CURIE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^ENS[A-Z]*G[0-9]{11}$"),
    re.compile(r"^AT[1-5MC]G[0-9]{5}$"),
    re.compile(r"^Os[0-9]{2}g[0-9]{7}$"),
    re.compile(r"^ENSRNA[0-9]+$"),
    re.compile(r"^EPlORYSAT[0-9]+$"),
    re.compile(r"^FBgn[0-9]{7}$"),
    re.compile(r"^WBGene[0-9]{8}$"),
)

_TAXON_RE = re.compile(r"^NCBITaxon:[0-9]+$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_PMCID_RE = re.compile(r"\b(PMC[0-9]{1,12})\b")
_TOKEN_RE = re.compile(r"^[!-~]+$")
_EXPLICIT_SECRET_RE = re.compile(
    r"(?:"
    r"(?i:\bbearer\s+\S+|(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-)[A-Za-z0-9_-]{6,})"
    r"|\beyJ[A-Za-z0-9_-]{4,}\.eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b"
    r"|\b(?:AKIA|ASIA|AROA|AIDA|ANPA|ANVA|APKA)[A-Z0-9]{16}\b"
    r")"
)
_QUOTED_SNIPPET_RE = re.compile(
    r'"[^"\n]*\s+[^"\n]*"|\u201c[^\u201d\n]*\s+[^\u201d\n]*\u201d|"[^"\n]{12,}"|\u201c[^\u201d\n]{12,}\u201d'
)
_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Zl", "Zp", "Cn"})
_METADATA_BLOCK_RE = re.compile(r"<!--\s*a4b-term-proposal:v1\s*\n(.*?)\n\s*-->", re.DOTALL)
_DEDUP_LINE_RE = re.compile(r"(?im)^dedup-key\s*:\s*(.+?)\s*$")
_FORM_SECTION_RE = re.compile(r"^###\s+(.+?)\s*\n(.*?)(?=^###\s+|\Z)", re.MULTILINE | re.DOTALL)
_ISSUE_URL_NUM_RE = re.compile(r"/issues/([1-9][0-9]*)\b")


class TermProposalError(RuntimeError):
    """Raised when local validation, hygiene checks, deduplication, or submission fails."""

    def __init__(
        self,
        message: str,
        *,
        exit_code: int = 1,
        extra: dict[str, Any] | None = None,
        fatal: bool = False,
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.extra = extra or {}
        self.fatal = fatal


class _ResponseTooLargeError(TermProposalError):
    """Internal signal that a GitHub issues page exceeded MAX_RESPONSE_BYTES."""


@dataclass(frozen=True)
class TermProposalItem:
    proposal_type: str
    target_kind: str
    surface_label: str
    pmcid: str
    reason: str
    candidate_curie: str | None = None
    official_uri: str | None = None
    taxon: str | None = None
    quote: str | None = None
    sentence_sha256: str | None = None
    short_anchor: str | None = None
    dedup_key: str = ""
    curie_key: str | None = None
    keys: tuple[str, ...] = field(default_factory=tuple)


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"redirect to {newurl!r} not followed", headers, fp)


def _has_forbidden_chars(text: str, *, allow_newlines: bool = False) -> bool:
    for ch in text:
        if ch == "\n":
            if not allow_newlines:
                return True
            continue
        if ch in ("\r", "\t"):
            return True
        cp = ord(ch)
        if cp < 32 or cp == 127:
            return True
        if unicodedata.category(ch) in _FORBIDDEN_CATEGORIES:
            return True
    return False


def _clean_single_line(value: Any, label: str, *, required: bool = True, max_len: int = 500) -> str | None:
    if value is None:
        if required:
            raise TermProposalError(f"{label} is required")
        return None
    if not isinstance(value, str):
        raise TermProposalError(f"{label} must be a string")
    if _has_forbidden_chars(value, allow_newlines=False):
        raise TermProposalError(f"{label} must not contain newlines, tabs, or control characters")
    cleaned = value.strip()
    if not cleaned:
        if required:
            raise TermProposalError(f"{label} must not be empty")
        return None
    if len(cleaned) > max_len:
        raise TermProposalError(f"{label} length {len(cleaned)} exceeds {max_len}-char limit")
    return cleaned


def _clean_multiline(value: Any, label: str, *, required: bool = True, max_len: int = 4000) -> str | None:
    if value is None:
        if required:
            raise TermProposalError(f"{label} is required")
        return None
    if not isinstance(value, str):
        raise TermProposalError(f"{label} must be a string")
    normalized = value.replace("\r\n", "\n")
    if _has_forbidden_chars(normalized, allow_newlines=True):
        raise TermProposalError(f"{label} must not contain tabs, CR, or control characters")
    cleaned = normalized.strip()
    if not cleaned:
        if required:
            raise TermProposalError(f"{label} must not be empty")
        return None
    if len(cleaned) > max_len:
        raise TermProposalError(f"{label} length {len(cleaned)} exceeds {max_len}-char limit")
    return cleaned


def normalize_term_label(label: str) -> str:
    """Tier-1 deterministic normalization for proposal deduplication keys."""
    text = unicodedata.normalize("NFKC", label).strip()
    if text.startswith("UNRESOLVED:"):
        text = text[len("UNRESOLVED:"):].strip()
    text = text.casefold()
    text = re.sub(r"[\u2010-\u2015/\-]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def is_blocklisted_label(label: str) -> bool:
    """Return True if label matches the generic experimental / comparator blocklist."""
    norm = normalize_term_label(label)
    if not norm:
        return True
    return norm in COMPARATOR_BLOCKLIST or norm.replace(" ", "") in COMPARATOR_BLOCKLIST


def compute_dedup_keys(
    kind: str,
    label: str,
    candidate_curie: str | None = None,
) -> tuple[str, str | None, tuple[str, ...]]:
    """Compute canonical `<kind>:<normalized_label>` and optional `<kind>:<curie>` keys."""
    norm_kind = kind.strip().casefold()
    norm_label = normalize_term_label(label)
    if not norm_label:
        raise TermProposalError("surface label normalizes to an empty string")
    dedup_key = f"{norm_kind}:{norm_label}"
    curie_key = f"{norm_kind}:{candidate_curie.strip()}" if candidate_curie else None
    keys = (dedup_key, curie_key) if curie_key else (dedup_key,)
    return dedup_key, curie_key, keys


def validate_candidate_curie(
    curie: str | None,
    kind: str,
    reg: Registry | None = None,
    taxon: str | None = None,
) -> str | None:
    if curie is None:
        return None
    cleaned = _clean_single_line(curie, "candidate_curie", required=False, max_len=200)
    if not cleaned or cleaned.upper() == "NONE":
        return None
    if cleaned.startswith("WBbt:"):
        if kind != "anatomy" or not re.fullmatch(r"^WBbt:[0-9]{7}$", cleaned):
            raise TermProposalError(
                f"candidate_curie {cleaned!r} does not match an allowed format/v0.4 CURIE pattern for kind {kind!r}"
            )
        if taxon is not None and taxon != "NCBITaxon:6239":
            raise TermProposalError(
                f"candidate_curie {cleaned!r} (WBbt) is scoped to Caenorhabditis elegans (NCBITaxon:6239) anatomy, got taxon {taxon!r}"
            )
        return cleaned
    if cleaned.startswith("PO:"):
        if kind != "anatomy" or not re.fullmatch(r"^PO:[0-9]{7}$", cleaned):
            raise TermProposalError(
                f"candidate_curie {cleaned!r} does not match an allowed format/v0.4 CURIE pattern for kind {kind!r}"
            )
        if taxon is not None and not is_plant_taxon(taxon, reg=reg):
            raise TermProposalError(
                f"candidate_curie {cleaned!r} (PO) is scoped to plant anatomy, got non-plant taxon {taxon!r}"
            )
        return cleaned
    if any(pat.fullmatch(cleaned) for pat in ONTOLOGY_CURIE_PATTERNS):
        return cleaned
    if kind in GENE_KINDS:
        if any(pat.fullmatch(cleaned) for pat in GENE_CURIE_PATTERNS):
            return cleaned
        if reg is not None:
            rec = reg.get(cleaned)
            if rec is not None and rec.get("type") == "gene":
                return cleaned
    raise TermProposalError(
        f"candidate_curie {cleaned!r} does not match an allowed format/v0.4 CURIE pattern for kind {kind!r}"
    )


def validate_official_uri(uri: str | None) -> str | None:
    cleaned = _clean_single_line(uri, "official_uri", required=False, max_len=1000)
    if cleaned is None:
        return None
    parsed = urllib.parse.urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host or host not in ALLOWED_ONTOLOGY_HOSTS:
        raise TermProposalError(
            f"official_uri {cleaned!r} must use https:// on an allowlisted ontology host: "
            + ", ".join(sorted(ALLOWED_ONTOLOGY_HOSTS))
        )
    return cleaned


def _load_leak_guard(repo_root: Path | None = None) -> tuple[Any, re.Pattern[str] | None]:
    root = repo_root
    if root is None:
        try:
            root = find_repo_root()
        except FileNotFoundError as exc:
            raise TermProposalError("required path-leak guard scripts/check_path_leaks.py could not be located", fatal=True) from exc
    try:
        matcher = _load_leak_matcher(root)
    except (FileNotFoundError, ImportError) as exc:
        raise TermProposalError("required path-leak guard scripts/check_path_leaks.py is missing", fatal=True) from exc
    mod = sys.modules.get("_a4b_check_path_leaks")
    blocked_re: re.Pattern[str] | None = None
    if mod is not None:
        env_blocked = os.environ.get("A4B_BLOCKED_TERMS")
        try:
            blocked_terms, _ = mod.load_blocked_terms(None, env_blocked)
            blocked_re = mod.compile_blocked_pattern(blocked_terms)
        except ValueError as exc:
            raise TermProposalError("invalid A4B_BLOCKED_TERMS configuration", fatal=True) from exc
    return matcher, blocked_re


def assert_no_leaks(text: str, where: str, *, repo_root: Path | None = None) -> None:
    """Fail hard if text contains tokens, paths, usernames, hostnames, emails, or A4B_BLOCKED_TERMS."""
    if _EXPLICIT_SECRET_RE.search(text):
        raise TermProposalError(f"credential or token-like string disallowed in {where}", fatal=True)
    matcher, blocked_re = _load_leak_guard(repo_root)
    hit = matcher(text, blocked_re)
    if hit is not None:
        rule, _snippet = hit
        raise TermProposalError(f"private path or identifier leaked into {where} ({rule})", fatal=True)
    lower = text.casefold()
    for tok in _runtime_forbidden_tokens():
        if "/" in tok or "\\" in tok:
            if tok.casefold() in lower:
                raise TermProposalError(f"local home path leaked into {where}", fatal=True)
        elif re.search(rf"(?<![A-Za-z0-9_]){re.escape(tok)}(?![A-Za-z0-9_])", text, flags=re.IGNORECASE):
            raise TermProposalError(f"local account/host identifier leaked into {where}", fatal=True)


def assert_json_no_leaks(value: Any, where: str, *, repo_root: Path | None = None) -> None:
    """Recursively verify every string/key in a JSON-serializable object passes assert_no_leaks."""
    if value is None or isinstance(value, (bool, int, float)):
        return
    if isinstance(value, dict):
        for k, v in value.items():
            assert_json_no_leaks(k, f"{where}.<key>", repo_root=repo_root)
            assert_json_no_leaks(v, f"{where}.{k}", repo_root=repo_root)
        return
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            assert_json_no_leaks(item, f"{where}[{idx}]", repo_root=repo_root)
        return
    assert_no_leaks(str(value), where, repo_root=repo_root)


def sanitize_error_message(message: str, *, repo_root: Path | None = None) -> str:
    """Redact any credentials, runtime paths/accounts/hosts, or A4B_BLOCKED_TERMS from error text."""
    cleaned = "".join(ch for ch in message if ch.isprintable() or ch == "\n").strip()
    if not cleaned:
        return "command failed"
    cleaned = _EXPLICIT_SECRET_RE.sub("[removed]", cleaned)
    for tok in _runtime_forbidden_tokens():
        if tok:
            cleaned = re.sub(re.escape(tok), "[removed]", cleaned, flags=re.IGNORECASE)
    try:
        matcher, blocked_re = _load_leak_guard(repo_root)
    except TermProposalError:
        return "[redacted error output: leak guard unavailable]"
    if blocked_re is not None:
        cleaned = blocked_re.sub("[removed]", cleaned)
    if matcher(cleaned, blocked_re) is not None:
        return "[redacted path/identifier in error output]"
    return cleaned


def _scrub_gh_stderr(stderr: str, *, repo_root: Path | None = None) -> str:
    cleaned = _gh_error_line(stderr)
    if not cleaned:
        return "command returned non-zero status"
    for tok in _runtime_forbidden_tokens():
        if tok:
            cleaned = re.sub(re.escape(tok), "[removed]", cleaned, flags=re.IGNORECASE)
    try:
        matcher, blocked_re = _load_leak_guard(repo_root)
    except TermProposalError:
        return "[redacted gh output: leak guard unavailable]"
    if blocked_re is not None:
        cleaned = blocked_re.sub("[removed]", cleaned)
    if matcher(cleaned, blocked_re) is not None:
        return "[redacted path/identifier in gh output]"
    return cleaned


def _inside_git_tree(path: Path) -> Path | None:
    for parent in (path, *path.parents):
        if (parent / ".git").exists():
            return parent
    return None


def _read_yaml_no_alias(path: Path) -> dict[str, Any]:
    name = path.name
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise TermProposalError(f"required file not found: {name}") from exc
    except OSError as exc:
        raise TermProposalError(f"cannot stat {name}: {type(exc).__name__}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise TermProposalError(f"{name} must be a regular file, not a symlink")
    if st.st_size > MAX_ENTRY_FILE_BYTES:
        raise TermProposalError(f"{name} exceeds {MAX_ENTRY_FILE_BYTES}-byte limit")
    try:
        raw = path.read_text(encoding="utf-8")
        doc = yaml.load(raw, Loader=_NoAliasLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError, _AliasUsed, RecursionError, ValueError) as exc:
        raise TermProposalError(f"invalid YAML in {name}: {exc}") from exc
    if not isinstance(doc, dict):
        raise TermProposalError(f"{name} must contain a YAML mapping")
    return doc


def _resolve_access_status(
    pmcid: str,
    *,
    paper_dir: Path | None = None,
    explicit_access_status: str | None = None,
    repo_root: Path | None = None,
) -> str:
    if paper_dir is not None:
        doc = _read_yaml_no_alias(paper_dir / "paper.yaml")
        status = doc.get("access_status")
        if status in VALID_ACCESS_STATUSES:
            return str(status)
        return FREE_TO_READ_NO_REUSE
    if repo_root is not None:
        candidate = repo_root / "papers" / pmcid[:7] / pmcid / "paper.yaml"
        if candidate.exists():
            doc = _read_yaml_no_alias(candidate)
            status = doc.get("access_status")
            if status in VALID_ACCESS_STATUSES:
                return str(status)
            return FREE_TO_READ_NO_REUSE
    if explicit_access_status is not None:
        if explicit_access_status not in VALID_ACCESS_STATUSES:
            raise TermProposalError(
                f"access_status must be one of {sorted(VALID_ACCESS_STATUSES)}, got {explicit_access_status!r}"
            )
        return explicit_access_status
    return FREE_TO_READ_NO_REUSE


def _load_cached_paper_text(pmcid: str, text_cache_dir: Path | None = None) -> str | None:
    dirs: list[Path] = []
    if text_cache_dir is not None:
        dirs.append(text_cache_dir)
    else:
        env_dir = os.environ.get(TEXT_CACHE_ENV, "").strip()
        if env_dir:
            dirs.append(Path(env_dir).expanduser())
        default_dir = default_text_cache_dir()
        if default_dir is not None and default_dir not in dirs:
            dirs.append(default_dir)
    for cache_dir in dirs:
        txt_path = cache_dir / f"{pmcid}.txt"
        try:
            st = os.lstat(txt_path)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise TermProposalError(f"cached paper text {txt_path.name} must be a regular file, not a symlink")
        if st.st_size > 20 * 1024 * 1024:
            raise TermProposalError(f"cached paper text {txt_path.name} exceeds 20 MiB limit")
        return txt_path.read_text(encoding="utf-8")
    return None


def _ensure_non_reuse_paper_text(
    pmcid: str,
    access_status: str,
    *,
    text_cache_dir: Path | None = None,
    paper_text: str | None = None,
) -> str | None:
    """Obtain local cached or live-fetched full text for non-reuse overlap checking; fail closed if unavailable."""
    if access_status == OPEN_ACCESS_REUSE:
        return paper_text
    if paper_text is not None:
        if not paper_text.strip():
            raise TermProposalError(
                f"non-reuse 9-word overlap check requires non-empty paper text for {pmcid} ({access_status})",
                fatal=True,
            )
        return paper_text
    cached = _load_cached_paper_text(pmcid, text_cache_dir=text_cache_dir)
    if cached and cached.strip():
        return cached
    try:
        fetched_text, _where = fetch_open_access_text(pmcid, None)
    except PaperTextError as exc:
        raise TermProposalError(
            f"non-reuse 9-word overlap check requires cached or fetched paper text for {pmcid} ({access_status}); "
            "set A4B_TEXT_CACHE (for example via a4b check-paper) or ensure full text is fetchable",
            fatal=True,
        ) from exc
    if not fetched_text or not fetched_text.strip():
        raise TermProposalError(
            f"fetched paper text for {pmcid} ({access_status}) is empty; refusing unverified non-reuse proposal",
            fatal=True,
        )
    return fetched_text


def check_non_reuse_quote_safety(
    *,
    access_status: str,
    quote: str | None,
    reason: str | None,
    short_anchor: str | None,
    texts_to_scan: list[str],
    paper_text: str | None,
) -> None:
    """Enforce zero paper quotes or >=9-word article overlap for non-reuse papers."""
    if access_status == OPEN_ACCESS_REUSE:
        return
    if quote is not None and quote.strip():
        raise TermProposalError(
            f"--quote is forbidden when access_status is {access_status!r}; "
            "use sentence_sha256 + short_anchor or your own brief paraphrase",
            fatal=True,
        )
    if reason and _QUOTED_SNIPPET_RE.search(reason):
        raise TermProposalError(
            f"justification must not contain quotation-marked article snippets when access_status is {access_status!r}",
            fatal=True,
        )
    if short_anchor is not None:
        words = short_anchor.split()
        if len(words) > MAX_ANCHOR_WORDS:
            raise TermProposalError(
                f"short_anchor exceeds {MAX_ANCHOR_WORDS}-word limit ({len(words)} words)",
                fatal=True,
            )
    if not (paper_text and paper_text.strip()):
        raise TermProposalError(
            f"non-reuse 9-word overlap check requires paper text for {access_status!r}; "
            "populate A4B_TEXT_CACHE via a4b check-paper or fetch article text",
            fatal=True,
        )
    paper_runs = word_runs(paper_text, 9, paper=True)
    if paper_runs:
        for field_text in texts_to_scan:
            if field_text and (word_runs(field_text, 9, paper=False) & paper_runs):
                raise TermProposalError(
                    f"proposal text shares >= 9 consecutive words with cached non-reuse paper text ({access_status})",
                    fatal=True,
                )


def _exact_registry_matches(
    reg: Registry,
    kind: str,
    surface_label: str,
    taxon: str | None,
) -> list[dict[str, Any]]:
    clean = surface_label.strip()
    if clean.startswith("UNRESOLVED:"):
        clean = clean[len("UNRESOLVED:"):].strip()
    q_low = clean.casefold()
    if kind == "organism":
        hits = reg.lookup_taxon(clean, limit=25, emit_notices=False)
        out: list[dict[str, Any]] = []
        for h in hits:
            if not h:
                continue
            names = [h["id"], h["name"], *h.get("synonyms", [])]
            if any(str(n).casefold() == q_low for n in names):
                out.append(h)
        return out
    reg_type = REGISTRY_TYPE_BY_KIND.get(kind)
    if not reg_type:
        return []
    with redirect_stderr(io.StringIO()):
        hits = reg.lookup(
            clean,
            taxon=taxon if kind in GENE_KINDS else None,
            limit=25,
            kind=reg_type,
        )
    exact: list[dict[str, Any]] = []
    for h in hits:
        if kind == "phenotype" and not re.fullmatch(r"MP:[0-9]{7}", str(h.get("id", ""))):
            continue
        names = [h["id"], h["name"], *h.get("synonyms", [])]
        if any(str(n).casefold() == q_low for n in names):
            exact.append(h)
    return exact


def _ambiguous_gene_matches(
    reg: Registry,
    surface_label: str,
    taxon: str | None,
) -> list[dict[str, Any]]:
    clean = surface_label.strip()
    q_low = clean.casefold()
    with redirect_stderr(io.StringIO()):
        hits = reg.lookup(clean, taxon=taxon, limit=25, kind="gene")
    matched: list[dict[str, Any]] = []
    for h in hits:
        if taxon and h.get("taxon") and h["taxon"] != taxon:
            continue
        names = [h["id"], h["name"], *h.get("synonyms", [])]
        if any(str(n).casefold() == q_low or str(n).casefold().startswith(q_low) for n in names):
            matched.append(h)
    return matched


def _infer_proposal_type(
    kind: str,
    candidate_curie: str | None,
    reg: Registry,
) -> str:
    if candidate_curie and candidate_curie.startswith("FPLX:"):
        return "protein_family_or_group"
    if kind in {"gene_set", "pathway_or_process", "cellular_component", "measured_outcome", "exposure", "complex"}:
        if candidate_curie and candidate_curie.startswith(("GO:", "PATO:", "EFO:", "OBI:")):
            return "new_ontology_term"
        return "map_inclusion_or_tier2_alias"
    if candidate_curie and reg.get(candidate_curie) is not None:
        return "synonym_or_alias_for_existing_id"
    return "new_ontology_term"


def validate_and_build_item(
    *,
    reg: Registry,
    pmcid: str,
    kind: str,
    label: str,
    proposal_type: str | None = None,
    candidate_curie: str | None = None,
    official_uri: str | None = None,
    taxon: str | None = None,
    reason: str | None = None,
    quote: str | None = None,
    sentence_sha256: str | None = None,
    short_anchor: str | None = None,
    access_status: str = FREE_TO_READ_NO_REUSE,
    paper_text: str | None = None,
    text_cache_dir: Path | None = None,
    repo_root: Path | None = None,
) -> TermProposalItem:
    """Validate a single term proposal against all local registry, ontology, paralog, and quote rules."""
    for raw_val, field_name in (
        (pmcid, "pmcid"),
        (kind, "kind"),
        (label, "label"),
        (proposal_type, "proposal_type"),
        (candidate_curie, "candidate_curie"),
        (official_uri, "official_uri"),
        (taxon, "taxon"),
        (reason, "reason"),
        (quote, "quote"),
        (sentence_sha256, "sentence_sha256"),
        (short_anchor, "short_anchor"),
    ):
        if isinstance(raw_val, str) and raw_val:
            assert_no_leaks(raw_val, field_name, repo_root=repo_root)

    clean_pmcid = validate_paper_id(pmcid)
    clean_kind = _clean_single_line(kind, "kind", required=True, max_len=100)
    assert clean_kind is not None
    if clean_kind == "other":
        raise TermProposalError(
            "kind 'other' is rejected; promote the term to a specific target_kind "
            "(single-paper cohorts do not belong in the global catalogue)"
        )
    if clean_kind not in TARGET_KINDS:
        raise TermProposalError(f"unsupported kind {clean_kind!r}; expected one of {', '.join(TARGET_KINDS)}")

    clean_label = _clean_single_line(label, "label", required=True, max_len=500)
    assert clean_label is not None
    if clean_label.startswith("UNRESOLVED:"):
        clean_label = clean_label[len("UNRESOLVED:"):].strip()
        if not clean_label:
            raise TermProposalError("label after 'UNRESOLVED:' must not be empty")

    if is_blocklisted_label(clean_label):
        raise TermProposalError(
            f"label {clean_label!r} matches the generic comparator/experimental blocklist and cannot be proposed"
        )

    clean_taxon = _clean_single_line(taxon, "taxon", required=False, max_len=100)
    if clean_taxon is not None and not _TAXON_RE.fullmatch(clean_taxon):
        raise TermProposalError(f"taxon must match NCBITaxon:<digits>, got {clean_taxon!r}")

    clean_curie = validate_candidate_curie(candidate_curie, clean_kind, reg=reg, taxon=clean_taxon)
    clean_uri = validate_official_uri(official_uri)

    resolved_type = _clean_single_line(proposal_type, "proposal_type", required=False, max_len=100)
    if resolved_type is None:
        resolved_type = _infer_proposal_type(clean_kind, clean_curie, reg)
    if resolved_type not in PROPOSAL_TYPES:
        raise TermProposalError(
            f"proposal_type {resolved_type!r} invalid; expected one of {', '.join(PROPOSAL_TYPES)}"
        )

    if (clean_kind in GENE_KINDS or resolved_type == "species_gene_table") and clean_taxon is None:
        raise TermProposalError(f"--taxon NCBITaxon:<digits> is required for {clean_kind}/{resolved_type} proposals")

    clean_reason = _clean_multiline(reason, "reason", required=True, max_len=4000)
    assert clean_reason is not None
    clean_quote = _clean_multiline(quote, "quote", required=False, max_len=2000)
    clean_sha = _clean_single_line(sentence_sha256, "sentence_sha256", required=False, max_len=64)
    if clean_sha is not None and not _SHA256_RE.fullmatch(clean_sha):
        raise TermProposalError(f"sentence_sha256 must be 64 lowercase hex characters, got {clean_sha!r}")
    clean_anchor = _clean_single_line(short_anchor, "short_anchor", required=False, max_len=500)

    # Fast local non-reuse checks (no network) before eligibility guards
    if access_status != OPEN_ACCESS_REUSE:
        if clean_quote is not None and clean_quote.strip():
            raise TermProposalError(
                f"--quote is forbidden when access_status is {access_status!r}; "
                "use sentence_sha256 + short_anchor or your own brief paraphrase",
                fatal=True,
            )
        if clean_reason and _QUOTED_SNIPPET_RE.search(clean_reason):
            raise TermProposalError(
                f"justification must not contain quotation-marked article snippets when access_status is {access_status!r}",
                fatal=True,
            )
        if clean_anchor is not None:
            words = clean_anchor.split()
            if len(words) > MAX_ANCHOR_WORDS:
                raise TermProposalError(
                    f"short_anchor exceeds {MAX_ANCHOR_WORDS}-word limit ({len(words)} words)",
                    fatal=True,
                )
    if clean_quote is not None and clean_quote.strip():
        raise TermProposalError(
            "verbatim --quote excerpts are not allowed in public GitHub issues under the No quotes rule; "
            "use --sentence-sha256 + --short-anchor or paraphrase in --reason",
            fatal=True,
        )

    # Paralog & short-abbreviation guard for gene/rna/protein
    if clean_kind in GENE_KINDS and resolved_type != "species_gene_table":
        is_short = len(clean_label) <= 4
        multi_hits = _ambiguous_gene_matches(reg, clean_label, clean_taxon)
        if resolved_type == "synonym_or_alias_for_existing_id":
            if is_short:
                raise TermProposalError(
                    f"refusing single-gene synonym mapping for short symbol {clean_label!r} (<= 4 chars); "
                    "use --proposal-type protein_family_or_group (with FPLX: or paralog list) if it spans a family"
                )
            if len(multi_hits) > 1:
                ids = ", ".join(f"{h['id']} ({h['name']})" for h in multi_hits[:5])
                raise TermProposalError(
                    f"refusing single-gene synonym mapping for ambiguous symbol {clean_label!r}; "
                    f"matches multiple genes ({ids}); use protein_family_or_group instead"
                )
        elif resolved_type == "protein_family_or_group":
            if not clean_curie and len(clean_reason.split()) < 3:
                raise TermProposalError(
                    "protein_family_or_group requires an FPLX: candidate CURIE or explicit paralog family justification"
                )
        elif is_short:
            raise TermProposalError(
                f"refusing bare <= 4-char {clean_kind} symbol {clean_label!r} under {resolved_type}; "
                "use protein_family_or_group with FPLX: or disambiguated full protein/gene name"
            )

    # Existing-registry pre-check (refuse locally with existing CURIE)
    if resolved_type == "species_gene_table":
        assert clean_taxon is not None
        if reg.has_gene_table(clean_taxon):
            raise TermProposalError(
                f"species {clean_taxon} already has a gene table in the local Registry; no proposal needed"
            )
    elif resolved_type != "protein_family_or_group":
        exact = _exact_registry_matches(reg, clean_kind, clean_label, clean_taxon)
        if exact:
            best = exact[0]
            raise TermProposalError(
                f"term {clean_label!r} ({clean_kind}) already resolves in local Registry to "
                f"{best['id']} ({best['name']}); update your paper YAML instead of filing an issue",
                extra={"existing_id": best["id"], "existing_name": best["name"]},
            )
        if resolved_type == "new_ontology_term" and clean_curie and reg.get(clean_curie) is not None:
            existing = reg.get(clean_curie)
            assert existing is not None
            raise TermProposalError(
                f"candidate CURIE {clean_curie} ({existing['name']}) already exists in Registry; "
                "use --proposal-type synonym_or_alias_for_existing_id instead of new_ontology_term"
            )
        if resolved_type == "synonym_or_alias_for_existing_id":
            if not clean_curie:
                raise TermProposalError(
                    "synonym_or_alias_for_existing_id requires --candidate-id naming the existing Registry CURIE"
                )
            existing = reg.get(clean_curie)
            if existing is None:
                raise TermProposalError(
                    f"candidate CURIE {clean_curie} was not found in local Registry; "
                    "use --proposal-type new_ontology_term if it belongs to a new ontology/subset"
                )
            expected_reg_type = REGISTRY_TYPE_BY_KIND.get(clean_kind)
            if expected_reg_type and existing.get("type") != expected_reg_type:
                raise TermProposalError(
                    f"candidate CURIE {clean_curie} has registry type {existing.get('type')!r}, "
                    f"expected {expected_reg_type!r} for kind {clean_kind!r}"
                )

    # Full non-reuse 9-word overlap check (fail closed if text cannot be loaded or fetched)
    if access_status != OPEN_ACCESS_REUSE:
        resolved_paper_text = _ensure_non_reuse_paper_text(
            clean_pmcid,
            access_status,
            text_cache_dir=text_cache_dir,
            paper_text=paper_text,
        )
        check_non_reuse_quote_safety(
            access_status=access_status,
            quote=clean_quote,
            reason=clean_reason,
            short_anchor=clean_anchor,
            texts_to_scan=[clean_label, clean_reason, clean_anchor or ""],
            paper_text=resolved_paper_text,
        )

    dedup_key, curie_key, keys = compute_dedup_keys(clean_kind, clean_label, clean_curie)
    return TermProposalItem(
        proposal_type=resolved_type,
        target_kind=clean_kind,
        surface_label=clean_label,
        pmcid=clean_pmcid,
        reason=clean_reason,
        candidate_curie=clean_curie,
        official_uri=clean_uri,
        taxon=clean_taxon,
        quote=None,
        sentence_sha256=clean_sha,
        short_anchor=clean_anchor,
        dedup_key=dedup_key,
        curie_key=curie_key,
        keys=keys,
    )


def _github_headers(url: str) -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    parsed = urllib.parse.urlparse(url)
    try:
        port = parsed.port
    except ValueError as exc:
        raise TermProposalError("invalid port in GitHub API URL") from exc
    if (
        parsed.scheme == "https"
        and (parsed.hostname or "").lower() == "api.github.com"
        and port in (None, 443)
    ):
        token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
        if token:
            if not _TOKEN_RE.fullmatch(token):
                raise TermProposalError("GITHUB_TOKEN/GH_TOKEN is not printable ASCII without spaces")
            headers["Authorization"] = f"Bearer {token}"
    return headers


def _http_get_json(url: str, *, timeout: int = REQUEST_TIMEOUT_SECONDS) -> Any:
    parsed = urllib.parse.urlparse(url)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise TermProposalError("invalid port in GitHub API URL") from exc
    if parsed.scheme not in _ALLOWED_GITHUB_SCHEMES or not parsed.netloc:
        raise TermProposalError(f"refusing disallowed GitHub API URL {url!r}")
    req = urllib.request.Request(url, headers=_github_headers(url))
    try:
        with urllib.request.build_opener(_RefuseRedirect).open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            hdrs = exc.headers
            retry_after = (hdrs.get("Retry-After") or "").strip() if hdrs is not None else ""
            remaining = (hdrs.get("X-RateLimit-Remaining") or "").strip() if hdrs is not None else ""
            if retry_after and re.fullmatch(r"[0-9]{1,6}", retry_after):
                raise TermProposalError(
                    f"GitHub API returned HTTP {exc.code} (rate limited; retry after {retry_after}s, or set GITHUB_TOKEN / use --dry-run / --print-url)"
                ) from None
            if remaining == "0" or exc.code == 429:
                raise TermProposalError(
                    f"GitHub API rate limit exceeded (HTTP {exc.code}); set GITHUB_TOKEN or retry later (or use --dry-run / --print-url)"
                ) from None
        raise TermProposalError(f"GitHub API returned HTTP {exc.code}") from None
    except (OSError, http.client.HTTPException) as exc:
        raise TermProposalError(f"GitHub API request failed: {type(exc).__name__}") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise _ResponseTooLargeError(f"GitHub API response exceeded {MAX_RESPONSE_BYTES} bytes")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise TermProposalError("GitHub API returned invalid JSON") from exc


def _cache_file_path(repo: str, api_base: str) -> Path | None:
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".cache")
    if _inside_git_tree(base) is not None:
        return None
    digest = hashlib.sha256(f"{api_base}|{repo}".encode("utf-8")).hexdigest()[:16]
    return base / "a4b" / f"term_proposals_{digest}.json"


def _invalidate_issue_cache(repo: str, api_base: str | None = None) -> None:
    try:
        clean_repo = validate_repo(repo)
    except Exception:
        return
    path = _cache_file_path(clean_repo, api_base or GITHUB_API)
    if path is None:
        return
    try:
        st = os.lstat(path)
    except OSError:
        return
    if not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode):
        try:
            path.unlink()
        except OSError:
            pass


def _read_issue_cache(path: Path | None) -> list[dict[str, Any]] | None:
    if path is None:
        return None
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    if st.st_size > MAX_RESPONSE_BYTES:
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    fetched_at = payload.get("fetched_at")
    issues = payload.get("issues")
    if not isinstance(fetched_at, (int, float)) or not isinstance(issues, list):
        return None
    if (time.time() - float(fetched_at)) > CACHE_TTL_SECONDS:
        return None
    return issues


def _write_issue_cache(path: Path | None, issues: list[dict[str, Any]]) -> None:
    if path is None:
        return
    try:
        if _inside_git_tree(path) is not None:
            return
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.is_symlink():
            return
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600)
            json.dump({"fetched_at": time.time(), "issues": issues}, fh)
    except OSError:
        return


def parse_issue_metadata(issue: dict[str, Any]) -> dict[str, Any]:
    """Extract normalized dedup keys, pmcid, state, author, and labels from a GitHub issue payload."""
    number = int(issue.get("number") or 0)
    url = str(issue.get("html_url") or "")
    state = str(issue.get("state") or "open").lower()
    title = str(issue.get("title") or "")
    body = str(issue.get("body") or "")
    raw_user = issue.get("user")
    author = str(raw_user.get("login") or "").strip().lower() if isinstance(raw_user, dict) else ""
    raw_labels = issue.get("labels") or []
    labels = frozenset(
        str(lbl["name"]).strip().lower()
        for lbl in raw_labels
        if isinstance(lbl, dict) and lbl.get("name")
    )

    pmcids: set[str] = set()
    keys: set[str] = set()
    items: list[dict[str, Any]] = []
    meta_keys: list[str] = []
    has_structured_items = False

    meta_m = _METADATA_BLOCK_RE.search(body)
    if meta_m:
        for line in meta_m.group(1).splitlines():
            stripped = line.strip()
            if not stripped or ":" not in stripped:
                continue
            k, v = stripped.split(":", 1)
            k_low = k.strip().lower()
            v_str = v.strip()
            if k_low == "pmcid" and not pmcids and re.fullmatch(r"PMC[0-9]{1,12}", v_str):
                pmcids.add(v_str)
            elif k_low == "keys":
                try:
                    parsed = json.loads(v_str)
                except ValueError:
                    parsed = []
                if isinstance(parsed, list):
                    for key in parsed:
                        if isinstance(key, str) and key.strip():
                            meta_keys.append(key.strip().casefold())
            elif k_low == "items":
                try:
                    parsed_items = json.loads(v_str)
                except ValueError:
                    parsed_items = []
                if isinstance(parsed_items, list):
                    for item in parsed_items:
                        if not isinstance(item, dict):
                            continue
                        items.append(item)
                        ik = str(item.get("target_kind") or item.get("kind") or "").strip()
                        il = str(item.get("surface_label") or item.get("label") or "").strip()
                        ic = item.get("candidate_curie")
                        if ic is not None:
                            ic = str(ic).strip() or None
                        if ik and il:
                            has_structured_items = True
                            try:
                                _, _, computed = compute_dedup_keys(ik, il, ic)
                                for ck in computed:
                                    keys.add(ck.casefold())
                            except TermProposalError:
                                pass

    if not has_structured_items:
        keys.update(meta_keys)

    # Parse GitHub Issue Form markdown sections when opened via web UI (first occurrence only; ignore injected headers after Justification)
    sections: dict[str, str] = {}
    saw_justification = False
    for m in _FORM_SECTION_RE.finditer(body):
        heading = m.group(1).strip().lower()
        val = m.group(2).strip()
        if heading == "justification":
            saw_justification = True
        elif saw_justification:
            continue
        if val and val != "_No response_" and heading not in sections:
            sections[heading] = val

    def _first_line(key: str) -> str | None:
        raw = sections.get(key, "").strip()
        if not raw:
            return None
        first = raw.splitlines()[0].strip()
        return first or None

    if not pmcids and "pmcid" in sections:
        pm_m = _PMCID_RE.search(sections["pmcid"])
        if pm_m:
            pmcids.add(pm_m.group(1))
    if not pmcids:
        title_m = _PMCID_RE.search(title)
        if title_m and "[term proposal]" in title.lower():
            pmcids.add(title_m.group(1))

    fk = _first_line("target kind")
    fl = _first_line("surface label")
    has_form_fields = bool(fk and fl)
    if fk and fl:
        fc = _first_line("candidate curie")
        if fc and fc.upper() == "NONE":
            fc = None
        try:
            _, _, computed = compute_dedup_keys(fk, fl, fc)
            for ck in computed:
                keys.add(ck.casefold())
        except TermProposalError:
            pass
        if not items:
            items.append({
                "proposal_type": _first_line("proposal type") or "",
                "target_kind": fk,
                "surface_label": fl,
                "pmcid": next(iter(pmcids), ""),
                "candidate_curie": fc,
                "official_uri": _first_line("official uri"),
                "taxon": _first_line("taxon"),
                "justification": sections.get("justification", ""),
            })

    if not has_structured_items and not has_form_fields and "justification" not in sections:
        for m in _DEDUP_LINE_RE.finditer(body):
            keys.add(m.group(1).strip().casefold())

    return {
        "number": number,
        "url": url,
        "state": state,
        "author": author,
        "labels": labels,
        "title": title,
        "body": body,
        "comments_count": int(issue.get("comments") or 0),
        "pmcids": pmcids,
        "keys": keys,
        "items": items,
    }


def _fetch_term_proposal_issues(
    repo: str,
    *,
    use_cache: bool = True,
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch open + closed `term-proposal` issues; returns (parsed_issues, from_cache)."""
    clean_repo = validate_repo(repo)
    cache_path = _cache_file_path(clean_repo, GITHUB_API) if use_cache else None
    cached = _read_issue_cache(cache_path)
    if cached is not None:
        return [parse_issue_metadata(item) for item in cached if isinstance(item, dict)], True

    per_page = 100
    collected: list[dict[str, Any]] = []
    while True:
        collected = []
        oversized = False
        exhausted = False
        for page in range(1, MAX_ISSUE_PAGES + 1):
            query = urllib.parse.urlencode({
                "labels": PROPOSAL_LABEL,
                "state": "all",
                "per_page": per_page,
                "page": page,
            })
            url = f"{GITHUB_API}/repos/{clean_repo}/issues?{query}"
            try:
                payload = _http_get_json(url)
            except _ResponseTooLargeError:
                if per_page <= 1:
                    raise
                per_page = max(1, per_page // 4)
                oversized = True
                break
            if not isinstance(payload, list):
                raise TermProposalError("GitHub issues API did not return a JSON list")
            page_issues = [item for item in payload if isinstance(item, dict) and "pull_request" not in item]
            collected.extend(page_issues)
            if len(payload) < per_page:
                break
            if page == MAX_ISSUE_PAGES:
                exhausted = True
        if oversized:
            continue
        if exhausted:
            raise TermProposalError(
                f"GitHub term-proposal issue listing exceeded {MAX_ISSUE_PAGES} pages (per_page={per_page}); "
                "refusing incomplete duplicate check"
            )
        break

    if use_cache:
        _write_issue_cache(cache_path, collected)
    return [parse_issue_metadata(item) for item in collected], False


def fetch_term_proposal_issues(
    repo: str,
    *,
    use_cache: bool = True,
) -> list[dict[str, Any]]:
    """Fetch open + closed `term-proposal` issues from GitHub REST API with pagination and 15-min cache."""
    issues, _ = _fetch_term_proposal_issues(repo, use_cache=use_cache)
    return issues


def _match_existing_issues(
    item: TermProposalItem,
    issues: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return (open_duplicate, closed_rejected_duplicate) matching item's keys."""
    wanted = {k.casefold() for k in item.keys}
    open_match: dict[str, Any] | None = None
    rejected_match: dict[str, Any] | None = None
    for iss in issues:
        if not (wanted & iss["keys"]):
            continue
        if iss["state"] == "open" and open_match is None:
            open_match = iss
        elif iss["state"] == "closed" and (iss["labels"] & REJECTED_LABELS) and rejected_match is None:
            rejected_match = iss
    return open_match, rejected_match


def _find_open_paper_issue(pmcid: str, issues: list[dict[str, Any]]) -> dict[str, Any] | None:
    for iss in issues:
        if iss["state"] == "open" and pmcid in iss["pmcids"]:
            return iss
    return None


def _run_gh(args: list[str], *, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["gh", *args],
            input=input_text,
            capture_output=True,
            text=True,
            check=False,
            timeout=60.0,
        )
    except FileNotFoundError as exc:
        raise TermProposalError("gh CLI is not installed; use --print-url or --dry-run") from exc
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise TermProposalError(f"gh execution failed: {type(exc).__name__}") from exc


def _issue_has_pmcid_sighting(repo: str, issue: dict[str, Any], pmcid: str) -> bool:
    if pmcid in issue["pmcids"] or re.search(rf"\b{re.escape(pmcid)}\b", issue["body"]):
        return True
    if issue["number"] <= 0:
        return False
    clean_repo = validate_repo(repo)
    for page in range(1, MAX_ISSUE_PAGES + 1):
        url = f"{GITHUB_API}/repos/{clean_repo}/issues/{issue['number']}/comments?per_page=100&page={page}"
        payload = _http_get_json(url)
        if not isinstance(payload, list):
            return False
        for comment in payload:
            if isinstance(comment, dict):
                cbody = str(comment.get("body") or "")
                if re.search(rf"\b{re.escape(pmcid)}\b", cbody):
                    return True
        if len(payload) < 100:
            break
    return False


def _post_sighting_comment(repo: str, issue: dict[str, Any], pmcid: str) -> bool:
    """Post `Seen in <PMCID>.` via gh if not already noted; returns True if posted."""
    if _issue_has_pmcid_sighting(repo, issue, pmcid):
        return False
    comment_body = f"Seen in {pmcid}."
    assert_no_leaks(comment_body, "issue comment")
    proc = _run_gh([
        "issue",
        "comment",
        "--repo",
        validate_repo(repo),
        "--body",
        comment_body,
        "--",
        str(issue["number"]),
    ])
    if proc.returncode != 0:
        raise TermProposalError(f"gh issue comment failed: {_scrub_gh_stderr(proc.stderr or proc.stdout)}")
    _invalidate_issue_cache(repo)
    return True


def _escape_json_for_html_comment(raw_json: str) -> str:
    """Escape '<' and '>' as standard JSON unicode escapes so user text cannot close '-->' or open '<!--'."""
    return raw_json.replace("<", "\\u003c").replace(">", "\\u003e")


def _escape_markdown_prose(text: str) -> str:
    """Neutralise live @mentions, #issue refs, and raw HTML tags/comments in rendered Markdown prose."""
    return (
        text.replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("@", "&#64;")
        .replace("#", "&#35;")
    )


def _escape_markdown_table_cell(text: str) -> str:
    """Escape Markdown table cell contents so pipes, backticks, HTML, @mentions, and #refs cannot escape."""
    return _escape_markdown_prose(text).replace("|", "&#124;").replace("`", "&#96;")


def render_issue_title(pmcid: str, items: list[TermProposalItem]) -> str:
    if len(items) == 1:
        it = items[0]
        raw = f"[Term proposal] {pmcid}: {it.target_kind} {it.surface_label!r}"
    else:
        raw = f"[Term proposal] {pmcid}: {len(items)} term(s)"
    collapsed = " ".join(raw.split())
    if len(collapsed) > MAX_TITLE_CHARS:
        return collapsed[: MAX_TITLE_CHARS - 3].rstrip() + "..."
    return collapsed


def render_issue_body(
    pmcid: str,
    access_status: str,
    items: list[TermProposalItem],
    *,
    truncated_count: int = 0,
) -> str:
    all_keys: list[str] = []
    seen_keys: set[str] = set()
    serialized_items: list[dict[str, Any]] = []
    for it in items:
        for k in it.keys:
            if k.casefold() not in seen_keys:
                seen_keys.add(k.casefold())
                all_keys.append(k)
        serialized_items.append({
            "proposal_type": it.proposal_type,
            "target_kind": it.target_kind,
            "surface_label": it.surface_label,
            "pmcid": it.pmcid,
            "candidate_curie": it.candidate_curie,
            "official_uri": it.official_uri,
            "taxon": it.taxon,
            "dedup_key": it.dedup_key,
            "curie_key": it.curie_key,
            "sentence_sha256": it.sentence_sha256,
            "short_anchor": it.short_anchor,
            "justification": it.reason,
        })

    keys_json = _escape_json_for_html_comment(json.dumps(all_keys, ensure_ascii=False))
    items_json = _escape_json_for_html_comment(json.dumps(serialized_items, ensure_ascii=False))
    lines = [
        "<!-- a4b-term-proposal:v1",
        f"pmcid: {pmcid}",
        f"access_status: {access_status}",
        f"keys: {keys_json}",
        f"items: {items_json}",
        "-->",
        "",
        "### PMCID",
        pmcid,
        "",
    ]

    if len(items) == 1:
        it = items[0]
        lines.extend([
            "### Proposal type",
            it.proposal_type,
            "",
            "### Target kind",
            it.target_kind,
            "",
            "### Surface label",
            _escape_markdown_prose(it.surface_label),
            "",
            "### Candidate CURIE",
            _escape_markdown_prose(it.candidate_curie or "NONE"),
            "",
            "### Official URI",
            _escape_markdown_prose(it.official_uri or "_No response_"),
            "",
            "### Taxon",
            _escape_markdown_prose(it.taxon or "_No response_"),
            "",
            "### Justification",
            _escape_markdown_prose(it.reason),
            "",
            "### Dedup key",
            _escape_markdown_prose(it.dedup_key),
        ])
        if it.sentence_sha256 or it.short_anchor:
            lines.extend(["", "### Locator fingerprint"])
            if it.sentence_sha256:
                lines.append(f"- sentence_sha256: `{it.sentence_sha256}`")
            if it.short_anchor:
                lines.append(f"- short_anchor: {_escape_markdown_prose(it.short_anchor)}")
        lines.append("")
        lines.append(f"Dedup-Key: {_escape_markdown_prose(it.dedup_key)}")
        if it.curie_key:
            lines.append(f"Dedup-Key: {_escape_markdown_prose(it.curie_key)}")
    else:
        lines.extend([
            f"Consolidated term proposals for `{pmcid}` ({len(items)} term(s)):",
            "",
            "| # | Proposal type | Target kind | Surface label | Candidate CURIE | Taxon | Dedup key |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        ])
        for idx, it in enumerate(items, start=1):
            lines.append(
                f"| {idx} | `{it.proposal_type}` | `{it.target_kind}` | "
                f"{_escape_markdown_table_cell(it.surface_label)} | "
                f"{_escape_markdown_table_cell(it.candidate_curie or 'NONE')} | "
                f"`{it.taxon or '-'}` | "
                f"{_escape_markdown_table_cell(it.dedup_key)} |"
            )
        lines.append("")
        for idx, it in enumerate(items, start=1):
            lines.extend([
                f"#### {idx}. `{it.target_kind}` — {_escape_markdown_prose(it.surface_label)}",
                f"- Proposal type: `{it.proposal_type}`",
                f"- Dedup-Key: {_escape_markdown_prose(it.dedup_key)}",
            ])
            if it.curie_key:
                lines.append(f"- Dedup-Key: {_escape_markdown_prose(it.curie_key)}")
            if it.candidate_curie:
                lines.append(f"- Candidate CURIE: {_escape_markdown_prose(it.candidate_curie)}")
            if it.official_uri:
                lines.append(f"- Official URI: {_escape_markdown_prose(it.official_uri)}")
            if it.taxon:
                lines.append(f"- Taxon: `{it.taxon}`")
            lines.append(f"- Justification: {_escape_markdown_prose(it.reason)}")
            lines.append("")
        if truncated_count > 0:
            lines.append(
                f"_Note: capped at {MAX_PROPOSALS_PER_ISSUE} items per issue ({truncated_count} additional term(s) omitted)._"
            )

    body = "\n".join(lines).strip() + "\n"
    if len(body) > MAX_ISSUE_BODY_CHARS:
        raise TermProposalError(f"rendered issue body exceeds {MAX_ISSUE_BODY_CHARS}-char limit")
    return body


def build_prefilled_issue_url(repo: str, title: str, body: str) -> str:
    clean_repo = validate_repo(repo)
    params = urllib.parse.urlencode({
        "template": "term_proposal.yml",
        "labels": PROPOSAL_LABEL,
        "title": title,
        "body": body,
    })
    return f"https://github.com/{clean_repo}/issues/new?{params}"


def _collect_entity_candidates(
    entity: Any,
    *,
    default_taxon: str | None,
    candidates: list[dict[str, Any]],
) -> None:
    if not isinstance(entity, dict):
        return
    kind = entity.get("kind")
    label = entity.get("label")
    if isinstance(kind, str) and isinstance(label, str) and kind in ID_KINDS and not entity.get("id"):
        candidates.append({
            "kind": kind,
            "label": label,
            "taxon": entity.get("taxon") or (default_taxon if kind in GENE_KINDS else None),
        })
    measures = entity.get("measures")
    if isinstance(measures, dict):
        _collect_entity_candidates(measures, default_taxon=default_taxon, candidates=candidates)


def extract_unresolved_from_paper(paper_dir: Path) -> tuple[str, str, list[dict[str, Any]]]:
    """Scan a paper folder's YAML files for unresolved ID_KINDS participants and UNRESOLVED: assays."""
    if paper_dir.is_symlink() or not paper_dir.is_dir():
        raise TermProposalError(f"paper directory {paper_dir.name} must be an existing directory, not a symlink")
    paper_doc = _read_yaml_no_alias(paper_dir / "paper.yaml")
    pmcid = validate_paper_id(paper_doc.get("pmcid") or paper_doc.get("paper_id"))
    access_status = _resolve_access_status(pmcid, paper_dir=paper_dir)
    exp_doc = _read_yaml_no_alias(paper_dir / "experiments.yaml")
    claims_doc = _read_yaml_no_alias(paper_dir / "claims.yaml")

    raw_candidates: list[dict[str, Any]] = []
    ctx_taxa: dict[str, str] = {}

    for model in exp_doc.get("models") or []:
        if not isinstance(model, dict):
            continue
        m_taxon = model.get("taxon") if isinstance(model.get("taxon"), str) else None
        for pert in model.get("perturbations") or []:
            if isinstance(pert, dict):
                _collect_entity_candidates(pert.get("entity"), default_taxon=m_taxon, candidates=raw_candidates)
        delivery = model.get("delivery")
        if isinstance(delivery, dict):
            for site in delivery.get("site") or []:
                _collect_entity_candidates(site, default_taxon=m_taxon, candidates=raw_candidates)
            driver = delivery.get("driver")
            if isinstance(driver, dict):
                for ct in driver.get("cell_type") or []:
                    _collect_entity_candidates(ct, default_taxon=m_taxon, candidates=raw_candidates)

    for ctx in exp_doc.get("contexts") or []:
        if not isinstance(ctx, dict):
            continue
        cid = ctx.get("context_id")
        c_taxon = ctx.get("taxon") if isinstance(ctx.get("taxon"), str) else None
        if isinstance(cid, str) and c_taxon:
            ctx_taxa[cid] = c_taxon
        for anat in ctx.get("anatomy") or []:
            _collect_entity_candidates(anat, default_taxon=c_taxon, candidates=raw_candidates)
        for ct in ctx.get("cell_type") or []:
            _collect_entity_candidates(ct, default_taxon=c_taxon, candidates=raw_candidates)
        _collect_entity_candidates(ctx.get("disease_state"), default_taxon=c_taxon, candidates=raw_candidates)

    for exp in exp_doc.get("experiments") or []:
        if not isinstance(exp, dict):
            continue
        assay = exp.get("assay")
        if isinstance(assay, str) and assay.startswith("UNRESOLVED:"):
            label = assay[len("UNRESOLVED:"):].strip()
            if label:
                raw_candidates.append({"kind": "assay", "label": label, "taxon": None})
        var = exp.get("variable")
        if isinstance(var, dict):
            e_taxon = ctx_taxa.get(str(exp.get("context_id") or ""))
            _collect_entity_candidates(var.get("entity"), default_taxon=e_taxon, candidates=raw_candidates)

    for claim in claims_doc.get("claims") or []:
        if not isinstance(claim, dict):
            continue
        c_taxon = ctx_taxa.get(str(claim.get("context_id") or ""))
        subj = claim.get("subject")
        if isinstance(subj, dict):
            if "entity" in subj:
                _collect_entity_candidates(subj.get("entity"), default_taxon=c_taxon, candidates=raw_candidates)
            else:
                _collect_entity_candidates(subj, default_taxon=c_taxon, candidates=raw_candidates)
        _collect_entity_candidates(claim.get("object"), default_taxon=c_taxon, candidates=raw_candidates)
        for cond in claim.get("conditions") or []:
            if isinstance(cond, dict):
                _collect_entity_candidates(cond.get("entity"), default_taxon=c_taxon, candidates=raw_candidates)
        comp = claim.get("comparison")
        if isinstance(comp, dict) and isinstance(comp.get("comparator"), dict):
            _collect_entity_candidates(comp["comparator"], default_taxon=c_taxon, candidates=raw_candidates)

    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for cand in raw_candidates:
        key = (cand["kind"], normalize_term_label(cand["label"]))
        if not key[1] or key in seen:
            continue
        seen.add(key)
        deduped.append(cand)
    return pmcid, access_status, deduped


def _load_proposals_overrides(path: Path | None) -> dict[tuple[str, str], dict[str, Any]]:
    if path is None:
        return {}
    name = path.name
    doc = _read_yaml_no_alias(path)
    entries = doc.get("proposals") if "proposals" in doc else doc.get("terms")
    if not isinstance(entries, list):
        raise TermProposalError(f"{name} must contain a 'proposals' list")
    overrides: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise TermProposalError(f"{name}: each proposal override must be a mapping")
        kind = str(entry.get("kind") or entry.get("target_kind") or "").strip()
        label = str(entry.get("label") or entry.get("surface_label") or "").strip()
        if not kind or not label:
            raise TermProposalError(f"{name}: each proposal override requires kind and label")
        overrides[(kind, normalize_term_label(label))] = entry
    return overrides


def _submit_or_preview(
    *,
    repo: str,
    pmcid: str,
    access_status: str,
    items: list[TermProposalItem],
    dry_run: bool,
    print_url: bool,
    filtered: list[dict[str, Any]] | None = None,
    truncated_count: int = 0,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    title = render_issue_title(pmcid, items)
    body = render_issue_body(pmcid, access_status, items, truncated_count=truncated_count)
    assert_no_leaks(title, "issue title", repo_root=repo_root)
    assert_no_leaks(body, "issue body", repo_root=repo_root)
    url = build_prefilled_issue_url(repo, title, body)
    assert_no_leaks(url, "prefilled issue URL", repo_root=repo_root)

    if print_url:
        return {
            "status": "print_url",
            "pmcid": pmcid,
            "repo": repo,
            "title": title,
            "body": body,
            "issue_url": url,
            "items": [it.__dict__ for it in items],
            "filtered": filtered or [],
            "truncated_count": truncated_count,
        }
    if dry_run:
        return {
            "status": "dry_run",
            "pmcid": pmcid,
            "repo": repo,
            "title": title,
            "body": body,
            "prefilled_url": url,
            "items": [it.__dict__ for it in items],
            "filtered": filtered or [],
            "truncated_count": truncated_count,
        }

    proc = _run_gh(
        ["issue", "create", "--repo", validate_repo(repo), "--title", title, "--body-file", "-", "--label", PROPOSAL_LABEL],
        input_text=body,
    )
    if proc.returncode != 0:
        raise TermProposalError(f"gh issue create failed: {_scrub_gh_stderr(proc.stderr or proc.stdout, repo_root=repo_root)}")
    _invalidate_issue_cache(repo)
    created_url = proc.stdout.strip().splitlines()[-1].strip() if proc.stdout.strip() else ""
    m = _ISSUE_URL_NUM_RE.search(created_url)
    return {
        "status": "created",
        "pmcid": pmcid,
        "repo": repo,
        "issue_number": int(m.group(1)) if m else None,
        "issue_url": created_url,
        "title": title,
        "items": [it.__dict__ for it in items],
        "filtered": filtered or [],
        "truncated_count": truncated_count,
    }


def _check_single_item_against_issues(
    *,
    repo: str,
    pmcid: str,
    item: TermProposalItem,
    issues: list[dict[str, Any]],
    comment_if_exists: bool,
    dry_run: bool,
    print_url: bool,
    force_reopen: bool,
    repo_root: Path | None,
) -> dict[str, Any] | None:
    open_dup, rejected_dup = _match_existing_issues(item, issues)
    if open_dup is not None:
        commented = False
        if comment_if_exists and not dry_run and not print_url:
            commented = _post_sighting_comment(repo, open_dup, pmcid)
        dup_res = {
            "status": "duplicate_open",
            "pmcid": pmcid,
            "repo": repo,
            "existing_issue_number": open_dup["number"],
            "existing_issue_url": open_dup["url"],
            "commented": commented,
            "dedup_key": item.dedup_key,
        }
        assert_json_no_leaks(dup_res, "suggest_term output", repo_root=repo_root)
        return dup_res
    if rejected_dup is not None and not force_reopen:
        raise TermProposalError(
            f"closed rejected issue #{rejected_dup['number']} ({rejected_dup['url']}) already matches "
            f"{item.dedup_key}; pass --force-reopen with new justification to re-file"
        )
    paper_open = _find_open_paper_issue(pmcid, issues)
    if paper_open is not None:
        raise TermProposalError(
            f"an open term-proposal issue #{paper_open['number']} ({paper_open['url']}) already exists for {pmcid}",
            extra={"existing_issue_number": paper_open["number"], "existing_issue_url": paper_open["url"]},
        )
    return None


def suggest_term(
    *,
    pmcid: str | None = None,
    kind: str | None = None,
    label: str | None = None,
    proposal_type: str | None = None,
    candidate_curie: str | None = None,
    official_uri: str | None = None,
    taxon: str | None = None,
    reason: str | None = None,
    quote: str | None = None,
    sentence_sha256: str | None = None,
    short_anchor: str | None = None,
    access_status: str | None = None,
    from_paper: Path | None = None,
    proposals_file: Path | None = None,
    repo: str = UPSTREAM_REPO,
    dry_run: bool = False,
    print_url: bool = False,
    comment_if_exists: bool = False,
    force_reopen: bool = False,
    offline_force: bool = False,
    use_cache: bool = True,
    reg: Registry | None = None,
    repo_root: Path | None = None,
    text_cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Validate, deduplicate, and create (or preview) a single or consolidated `term-proposal` GitHub issue."""
    clean_repo = validate_repo(repo)
    resolved_root = repo_root
    if resolved_root is None:
        try:
            resolved_root = find_repo_root()
        except FileNotFoundError:
            resolved_root = None

    own_reg = reg is None
    active_reg = reg if reg is not None else Registry.load(repo_root=resolved_root)
    try:
        if from_paper is not None:
            return _suggest_from_paper(
                reg=active_reg,
                paper_dir=from_paper,
                proposals_file=proposals_file,
                repo=clean_repo,
                dry_run=dry_run,
                print_url=print_url,
                comment_if_exists=comment_if_exists,
                force_reopen=force_reopen,
                offline_force=offline_force,
                use_cache=use_cache,
                repo_root=resolved_root,
                text_cache_dir=text_cache_dir,
            )

        if not pmcid or not kind or not label:
            raise TermProposalError("single-term mode requires --pmcid, --kind, and --label (or pass --from-paper)", exit_code=2)
        clean_pmcid = validate_paper_id(pmcid)
        resolved_access = _resolve_access_status(
            clean_pmcid,
            explicit_access_status=access_status,
            repo_root=resolved_root,
        )
        paper_text = _load_cached_paper_text(clean_pmcid, text_cache_dir=text_cache_dir) if resolved_access != OPEN_ACCESS_REUSE else None
        item = validate_and_build_item(
            reg=active_reg,
            pmcid=clean_pmcid,
            kind=kind,
            label=label,
            proposal_type=proposal_type,
            candidate_curie=candidate_curie,
            official_uri=official_uri,
            taxon=taxon,
            reason=reason,
            quote=quote,
            sentence_sha256=sentence_sha256,
            short_anchor=short_anchor,
            access_status=resolved_access,
            paper_text=paper_text,
            text_cache_dir=text_cache_dir,
            repo_root=resolved_root,
        )

        # Leak check inputs before touching GitHub
        assert_no_leaks(item.surface_label, "surface_label", repo_root=resolved_root)
        assert_no_leaks(item.reason, "justification", repo_root=resolved_root)

        issues, dedup_err, from_cache = _fetch_issues_or_fail_closed(
            clean_repo,
            use_cache=use_cache,
            allow_offline=(dry_run or print_url or offline_force),
        )
        if issues is not None:
            dup_res = _check_single_item_against_issues(
                repo=clean_repo,
                pmcid=clean_pmcid,
                item=item,
                issues=issues,
                comment_if_exists=comment_if_exists,
                dry_run=dry_run,
                print_url=print_url,
                force_reopen=force_reopen,
                repo_root=resolved_root,
            )
            if dup_res is not None:
                return dup_res
            if from_cache and not (dry_run or print_url or offline_force):
                live_issues, dedup_err, _ = _fetch_issues_or_fail_closed(
                    clean_repo,
                    use_cache=False,
                    allow_offline=False,
                )
                if live_issues is not None:
                    dup_res = _check_single_item_against_issues(
                        repo=clean_repo,
                        pmcid=clean_pmcid,
                        item=item,
                        issues=live_issues,
                        comment_if_exists=comment_if_exists,
                        dry_run=dry_run,
                        print_url=print_url,
                        force_reopen=force_reopen,
                        repo_root=resolved_root,
                    )
                    if dup_res is not None:
                        return dup_res
        elif dedup_err and not (dry_run or print_url or offline_force):
            raise TermProposalError(dedup_err)

        res = _submit_or_preview(
            repo=clean_repo,
            pmcid=clean_pmcid,
            access_status=resolved_access,
            items=[item],
            dry_run=dry_run,
            print_url=print_url,
            repo_root=resolved_root,
        )
        if dedup_err:
            res["dedup_warning"] = dedup_err
        assert_json_no_leaks(res, "suggest_term output", repo_root=resolved_root)
        return res
    finally:
        if own_reg:
            active_reg.close()


def _fetch_issues_or_fail_closed(
    repo: str,
    *,
    use_cache: bool,
    allow_offline: bool,
) -> tuple[list[dict[str, Any]] | None, str | None, bool]:
    try:
        issues, from_cache = _fetch_term_proposal_issues(repo, use_cache=use_cache)
        return issues, None, from_cache
    except TermProposalError as exc:
        if allow_offline:
            return None, f"GitHub duplicate check unavailable ({exc}); proceeding offline", False
        raise TermProposalError(
            f"GitHub duplicate check failed ({exc}); pass --dry-run, --print-url, or --offline-force"
        ) from exc


def _filter_items_against_issues(
    *,
    repo: str,
    pmcid: str,
    valid_items: list[TermProposalItem],
    issues: list[dict[str, Any]],
    comment_if_exists: bool,
    dry_run: bool,
    print_url: bool,
    force_reopen: bool,
    filtered: list[dict[str, Any]],
) -> list[TermProposalItem]:
    paper_open = _find_open_paper_issue(pmcid, issues)
    if paper_open is not None:
        raise TermProposalError(
            f"an open term-proposal issue #{paper_open['number']} ({paper_open['url']}) already exists for {pmcid}",
            extra={"existing_issue_number": paper_open["number"], "existing_issue_url": paper_open["url"]},
        )
    eligible: list[TermProposalItem] = []
    for item in valid_items:
        open_dup, rejected_dup = _match_existing_issues(item, issues)
        if open_dup is not None:
            commented = False
            if comment_if_exists and not dry_run and not print_url:
                commented = _post_sighting_comment(repo, open_dup, pmcid)
            filtered.append({
                "kind": item.target_kind,
                "label": item.surface_label,
                "dedup_key": item.dedup_key,
                "category": "duplicate_open",
                "existing_issue_number": open_dup["number"],
                "existing_issue_url": open_dup["url"],
                "commented": commented,
            })
            continue
        if rejected_dup is not None and not force_reopen:
            filtered.append({
                "kind": item.target_kind,
                "label": item.surface_label,
                "dedup_key": item.dedup_key,
                "category": "duplicate_rejected",
                "existing_issue_number": rejected_dup["number"],
                "existing_issue_url": rejected_dup["url"],
            })
            continue
        eligible.append(item)
    return eligible


def _suggest_from_paper(
    *,
    reg: Registry,
    paper_dir: Path,
    proposals_file: Path | None,
    repo: str,
    dry_run: bool,
    print_url: bool,
    comment_if_exists: bool,
    force_reopen: bool,
    offline_force: bool,
    use_cache: bool,
    repo_root: Path | None,
    text_cache_dir: Path | None,
) -> dict[str, Any]:
    pmcid, access_status, raw_candidates = extract_unresolved_from_paper(paper_dir)
    overrides = _load_proposals_overrides(proposals_file)
    paper_text = _load_cached_paper_text(pmcid, text_cache_dir=text_cache_dir) if access_status != OPEN_ACCESS_REUSE else None

    filtered: list[dict[str, Any]] = []
    valid_items: list[TermProposalItem] = []

    for cand in raw_candidates:
        kind = cand["kind"]
        label = cand["label"]
        norm_key = (kind, normalize_term_label(label))
        ov = overrides.get(norm_key, {})
        reason = (
            ov.get("reason")
            or ov.get("justification")
            or f"Unresolved {kind} term encountered in {pmcid} after Registry.load() lookup."
        )
        try:
            item = validate_and_build_item(
                reg=reg,
                pmcid=pmcid,
                kind=str(ov.get("target_kind") or kind),
                label=label,
                proposal_type=ov.get("proposal_type"),
                candidate_curie=ov.get("candidate_curie") or ov.get("candidate_id"),
                official_uri=ov.get("official_uri") or ov.get("uri"),
                taxon=ov.get("taxon") or cand.get("taxon"),
                reason=str(reason),
                quote=ov.get("quote"),
                sentence_sha256=ov.get("sentence_sha256"),
                short_anchor=ov.get("short_anchor"),
                access_status=access_status,
                paper_text=paper_text,
                text_cache_dir=text_cache_dir,
                repo_root=repo_root,
            )
        except TermProposalError as exc:
            if exc.fatal:
                raise
            filtered.append({
                "kind": kind,
                "label": label,
                "reason": str(exc),
                "category": "local_guard",
            })
            continue
        assert_no_leaks(item.surface_label, "surface_label", repo_root=repo_root)
        assert_no_leaks(item.reason, "justification", repo_root=repo_root)
        valid_items.append(item)

    issues, dedup_err, from_cache = _fetch_issues_or_fail_closed(
        repo,
        use_cache=use_cache,
        allow_offline=(dry_run or print_url or offline_force),
    )

    if issues is not None:
        eligible = _filter_items_against_issues(
            repo=repo,
            pmcid=pmcid,
            valid_items=valid_items,
            issues=issues,
            comment_if_exists=comment_if_exists,
            dry_run=dry_run,
            print_url=print_url,
            force_reopen=force_reopen,
            filtered=filtered,
        )
        if eligible and from_cache and not (dry_run or print_url or offline_force):
            live_issues, dedup_err, _ = _fetch_issues_or_fail_closed(
                repo,
                use_cache=False,
                allow_offline=False,
            )
            if live_issues is not None:
                eligible = _filter_items_against_issues(
                    repo=repo,
                    pmcid=pmcid,
                    valid_items=eligible,
                    issues=live_issues,
                    comment_if_exists=comment_if_exists,
                    dry_run=dry_run,
                    print_url=print_url,
                    force_reopen=force_reopen,
                    filtered=filtered,
                )
    else:
        eligible = valid_items

    if not eligible:
        empty_res = {
            "status": "no_eligible_proposals",
            "pmcid": pmcid,
            "repo": repo,
            "items": [],
            "filtered": filtered,
            **({"dedup_warning": dedup_err} if dedup_err else {}),
        }
        assert_json_no_leaks(empty_res, "suggest_term output", repo_root=repo_root)
        return empty_res

    truncated_count = max(0, len(eligible) - MAX_PROPOSALS_PER_ISSUE)
    capped = eligible[:MAX_PROPOSALS_PER_ISSUE]
    res = _submit_or_preview(
        repo=repo,
        pmcid=pmcid,
        access_status=access_status,
        items=capped,
        dry_run=dry_run,
        print_url=print_url,
        filtered=filtered,
        truncated_count=truncated_count,
        repo_root=repo_root,
    )
    if dedup_err:
        res["dedup_warning"] = dedup_err
    assert_json_no_leaks(res, "suggest_term output", repo_root=repo_root)
    return res
