"""On-demand Open Targets open-core disease views, strict validation, rate limiting, and LRU byte-cap cache."""

from __future__ import annotations

import collections
import concurrent.futures
import contextlib
import contextvars
import hashlib
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import tempfile
import threading
import time
from typing import Any, Callable, Iterator
import urllib.error
import urllib.parse
import urllib.request

from fastapi import Request

from a4b._common import (
    FORBIDDEN_NON_OPEN_CORE_SOURCES,
    is_open_core_source as _is_open_core_source,
    load_open_core_source_table,
    normalise_ot_drug_provider,
)
from a4b._sqlite import sqlite3
from a4b.server.fts import (
    API_VERSION,
    PROGRESS_HANDLER_STEPS,
    QUERY_TIMEOUT_SECONDS,
    InvalidQueryError,
    QueryTimeoutError,
    assert_no_quote_fields,
    has_full_map_tables,
    query_node_links,
)

MONDO_ID_RE = re.compile(r"^MONDO_[0-9]{7}$")
RELEASE_RE = re.compile(r"^[0-9]{2}\.[0-9]{2}(?:\.[0-9]+)?$")
ENSEMBL_GENE_RE = re.compile(r"^ENSG[0-9]{11}$")
DATASOURCE_ID_RE = re.compile(r"^[A-Za-z0-9_]+$")
SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9_.-]+\.json$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

DEFAULT_OT_API_URL = "https://api.platform.opentargets.org/api/v4/graphql"
OT_USER_AGENT = "Python-urllib/3"
ENABLE_INDIRECT = True

DEFAULT_OT_CACHE_MAX_BYTES = 256 * 1024 * 1024
MAX_DISEASE_PAYLOAD_BYTES = 4 * 1024 * 1024
MAX_UPSTREAM_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_REQUEST_TOTAL_BYTES = 16 * 1024 * 1024
MAX_META_RESPONSE_BYTES = 1 * 1024 * 1024
MAX_ASSOC_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_DRUGS_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_EXPRESSION_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_JSON_CONTAINERS = 300_000
MAX_JSON_COMMAS = 1_000_000
MAX_VIEW_FILE_BYTES = 10 * 1024 * 1024
DEFAULT_REQUEST_TIMEOUT_SECONDS = 10.0
DEFAULT_TOTAL_FETCH_TIMEOUT_SECONDS = 25.0
DEFAULT_META_RELEASE_TTL_SECONDS = 60.0
DEFAULT_MAX_CONCURRENT_FETCHES = 4
DEFAULT_MAX_ROWS = 3000
DEFAULT_EXPRESSION_GENES = 5

DEFAULT_RATE_LIMIT_REQUESTS = 30
DEFAULT_RATE_LIMIT_WINDOW_SECONDS = 60.0
DEFAULT_UPSTREAM_RATE_LIMIT_REQUESTS = 20
DEFAULT_UPSTREAM_RATE_LIMIT_WINDOW_SECONDS = 60.0
MAX_TRACKED_IPS = 10_000
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")

EXPRESSION_LABEL = (
    "Expression of associated genes in healthy tissue (baseline levels). "
    "This is not a statement that the disease affects these tissues or cell types."
)
GENE_ORDER_BASIS = (
    "highest score from a single data source in this view "
    "(the Open Targets overall score, an aggregate, is not used for the order)"
)

_SOURCE_NAMES: dict[str, str] = {
    "eva": "ClinVar, germline (via EVA)",
    "eva_somatic": "ClinVar, somatic (via EVA)",
    "uniprot_variants": "UniProt, variants",
    "uniprot_literature": "UniProt, literature",
    "aact": "AACT (ClinicalTrials.gov)",
    "ema": "European Medicines Agency",
    "pmda": "PMDA (Japan)",
    "impc": "IMPC (mouse phenotypes)",
    "DICE": "DICE",
    "orphanet": "Orphanet",
    "expression_atlas": "Expression Atlas",
    "gtex": "GTEx",
    "open_targets": "Open Targets overall association score",
}

_STAGE_LABELS: dict[str, str] = {
    "UNKNOWN": "stage not known",
    "PRECLINICAL": "preclinical",
    "PHASE_1": "phase 1",
    "PHASE_1_2": "phase 1/2",
    "PHASE_2": "phase 2",
    "PHASE_2_3": "phase 2/3",
    "PHASE_3": "phase 3",
    "PHASE_4": "phase 4",
    "APPROVAL": "approved",
    "WITHDRAWN": "withdrawn",
}

Q_META = "query { meta { apiVersion { x y z } dataVersion { year month iteration } } }"
Q_ASSOCIATIONS = (
    "query($id: String!, $index: Int!, $size: Int!) { disease(efoId: $id) { id name\n"
    f"  associatedTargets(enableIndirect: {str(ENABLE_INDIRECT).lower()}, page: {{index: $index, size: $size}}) {{ count rows {{\n"
    "    target { id approvedSymbol } score datatypeScores { id score } datasourceScores { id score } } } } }"
)
Q_DRUGS = (
    "query($id: String!) { disease(efoId: $id) { id drugAndClinicalCandidates { count rows {\n"
    "  id maxClinicalStage\n"
    "  drug { id name drugType maximumClinicalStage\n"
    "    mechanismsOfAction { rows { mechanismOfAction actionType targets { id approvedSymbol } references { source ids } } } }\n"
    "  clinicalReports { id source provider origin type clinicalStage url } } } } }"
)
Q_EXPRESSION = (
    "query($gene: String!, $index: Int!, $size: Int!) { target(ensemblId: $gene) { id approvedSymbol\n"
    "  baselineExpression(page: {index: $index, size: $size}) { count rows {\n"
    "    datasourceId datatypeId unit median\n"
    "    tissueBiosample { biosampleId biosampleName } celltypeBiosample { biosampleId biosampleName }\n"
    "    tissueBiosampleFromSource celltypeBiosampleFromSource } } } }"
)

UpstreamFetcher = Callable[[str, dict[str, Any], float], dict[str, Any]]


class RateLimitExceededError(RuntimeError):
    """Raised when per-IP or global upstream rate limit is exceeded (HTTP 429)."""

    def __init__(self, message: str, *, retry_after: int = 1) -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class DiseaseNotFoundError(LookupError):
    """Raised when a valid MONDO ID does not exist in Open Targets / local mirror (HTTP 404)."""


class UpstreamTimeoutError(TimeoutError):
    """Raised when fetching from Open Targets times out (HTTP 504)."""


class UpstreamFetchError(RuntimeError):
    """Raised when Open Targets returns an invalid, untrusted, or failed response (HTTP 502)."""


class UpstreamBusyError(RuntimeError):
    """Raised when the upstream fetch concurrency limit is saturated (HTTP 503)."""

    def __init__(self, message: str = "upstream fetch concurrency limit reached", *, retry_after: int = 5) -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class CacheCorruptionError(RuntimeError):
    """Raised when a cached file fails checksum, path, or open-core verification."""


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant {token!r}")


def validate_mondo_id(raw_id: str | None) -> str:
    """Strictly validate a MONDO disease folder ID (`MONDO_[0-9]{7}`)."""
    if raw_id is None or not isinstance(raw_id, str) or not MONDO_ID_RE.fullmatch(raw_id):
        raise InvalidQueryError("invalid disease id; expected MONDO_0000000")
    return raw_id


def mondo_to_curie(disease_id: str) -> str:
    clean = validate_mondo_id(disease_id)
    return f"MONDO:{clean[6:]}"


def _normalise_curie(raw: str | None) -> str | None:
    if raw is None:
        return None
    m = re.fullmatch(r"([A-Za-z][A-Za-z0-9]*)_(\w+)", raw)
    return f"{m.group(1)}:{m.group(2)}" if m else raw


def _read_regular_file(path: Path, *, max_bytes: int | None = None) -> bytes:
    """Read a regular file without following symlinks, enforcing an optional byte limit."""
    if path.is_symlink():
        raise ValueError(f"{path} is a symlink; refused")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise ValueError(f"cannot open {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{path} is not a regular file; refused")
        if max_bytes is not None and st.st_size > max_bytes:
            raise ValueError(f"{path} exceeds byte limit of {max_bytes}")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            data = fh.read(max_bytes + 1) if max_bytes is not None else fh.read()
        if max_bytes is not None and len(data) > max_bytes:
            raise ValueError(f"{path} exceeds byte limit of {max_bytes}")
        return data
    finally:
        os.close(fd)


def _safe_child_dir(parent: Path, child_name: str, *, root_resolved: Path) -> Path:
    if not child_name or "/" in child_name or "\\" in child_name or child_name in {".", ".."} or "\x00" in child_name:
        raise ValueError(f"unsafe path segment {child_name!r}")
    candidate = parent / child_name
    if candidate.is_symlink():
        raise ValueError(f"symlink refused: {candidate}")
    resolved = candidate.resolve(strict=True)
    if resolved == root_resolved or not resolved.is_relative_to(root_resolved):
        raise ValueError(f"path escapes root: {candidate}")
    if not resolved.is_dir():
        raise ValueError(f"not a directory: {candidate}")
    return resolved


def _source_display_name(source_id: str, table: dict[str, dict[str, str]]) -> str:
    if source_id in _SOURCE_NAMES:
        return _SOURCE_NAMES[source_id]
    row = table.get(source_id)
    if row:
        name = (row.get("name_on_licence_page") or "").strip()
        if name and name != "(not listed)":
            return name
    return source_id


def _validate_finite_prob(val: Any, label: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise UpstreamFetchError(f"{label} must be numeric")
    f = float(val)
    if not math.isfinite(f) or not (0.0 <= f <= 1.0):
        raise UpstreamFetchError(f"{label} out of [0, 1] bounds")
    return f


def _validate_finite_nonneg(val: Any, label: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise UpstreamFetchError(f"{label} must be numeric")
    f = float(val)
    if not math.isfinite(f) or f < 0.0:
        raise UpstreamFetchError(f"{label} must be >= 0")
    return f


def _safe_drug_name(name: Any) -> str:
    if not isinstance(name, str) or not name.strip():
        return "no name given"
    clean = name.strip()
    return clean.capitalize() if re.fullmatch(r"[A-Z]+( [A-Z]+)*", clean) else clean


def _assert_strictly_open_core(
    payload: dict[str, Any],
    allowed: set[str],
    forbidden_lower: set[str],
    *,
    allow_project_source: bool = False,
) -> None:
    """Fail closed if any non-open_core layer, forbidden source, or non-finite value appears anywhere."""
    if payload.get("layer") != "open_core":
        raise ValueError(f"disease payload layer must be 'open_core', got {payload.get('layer')!r}")
    direct_allowed = allowed - {"open_targets"}

    def _walk(obj: Any, where: str) -> None:
        if isinstance(obj, float) and not math.isfinite(obj):
            raise ValueError(f"non-finite float at {where}")
        if isinstance(obj, dict):
            if "licence_layer" in obj and obj["licence_layer"] != "open_core":
                raise ValueError(f"non-open_core licence_layer at {where}")
            if "layer" in obj and obj["layer"] != "open_core":
                raise ValueError(f"non-open_core layer at {where}")
            for skey in ("source", "original_source", "order_source"):
                if skey in obj and obj[skey] is not None:
                    src = obj[skey]
                    if allow_project_source and where.startswith("payload.sources[") and skey == "source" and src == "project":
                        continue
                    if not _is_open_core_source(src, allowed, forbidden_lower):
                        raise ValueError(f"disallowed or non-open_core source {src!r} at {where}.{skey}")
                    if where.startswith("payload.drugs[") and skey == "source" and src == "open_targets":
                        raise ValueError(f"disallowed open_targets drug source at {where}")
            if "combines_datasources" in obj:
                combines = obj["combines_datasources"]
                if (
                    not isinstance(combines, list)
                    or not combines
                    or any(not _is_open_core_source(ds, direct_allowed, forbidden_lower) for ds in combines)
                ):
                    raise ValueError(f"disallowed or invalid combines_datasources at {where}: {combines!r}")
            for k, v in obj.items():
                _walk(v, f"{where}.{k}")
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                _walk(item, f"{where}[{idx}]")

    _walk(payload, "payload")


# ---------------------------------------------------------------- Rate Limiting


def extract_client_ip(request: Request, *, trust_proxy_headers: bool = False) -> str:
    """Extract client IP safely; only honor X-Real-IP / X-Forwarded-For from loopback when explicitly trusted."""
    direct = (request.client.host if request.client else "") or "unknown"
    if not trust_proxy_headers or direct not in {"127.0.0.1", "::1"}:
        return direct

    x_real = (request.headers.get("x-real-ip") or "").strip()
    if x_real:
        try:
            return str(ipaddress.ip_address(x_real))
        except ValueError:
            pass

    xff = request.headers.get("x-forwarded-for") or ""
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        for raw_ip in reversed(parts):
            try:
                parsed = ipaddress.ip_address(raw_ip)
            except ValueError:
                continue
            if not parsed.is_loopback:
                return str(parsed)
    return direct


class IpRateLimiter:
    """Thread-safe bounded sliding-window rate limiter per key."""

    def __init__(
        self,
        *,
        max_requests: int = DEFAULT_RATE_LIMIT_REQUESTS,
        window_seconds: float = DEFAULT_RATE_LIMIT_WINDOW_SECONDS,
        max_keys: int = MAX_TRACKED_IPS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_requests < 1:
            raise ValueError("max_requests must be >= 1")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be > 0")
        self.max_requests = int(max_requests)
        self.window_seconds = float(window_seconds)
        self.max_keys = max(16, int(max_keys))
        self._clock = clock
        self._lock = threading.Lock()
        self._hits: collections.OrderedDict[str, collections.deque[float]] = collections.OrderedDict()

    def check_and_record(self, key: str) -> None:
        now = self._clock()
        cutoff = now - self.window_seconds
        with self._lock:
            q = self._hits.get(key)
            if q is not None:
                while q and q[0] <= cutoff:
                    q.popleft()
                if len(q) >= self.max_requests:
                    retry_after = max(1, int(math.ceil(q[0] + self.window_seconds - now)))
                    self._hits.move_to_end(key)
                    raise RateLimitExceededError("rate limit exceeded", retry_after=retry_after)
                q.append(now)
                self._hits.move_to_end(key)
                return

            if len(self._hits) >= self.max_keys:
                # Prune expired keys first; fall back to oldest tracked key.
                expired = [
                    k for k, dq in self._hits.items() if not dq or dq[-1] <= cutoff
                ]
                for k in expired:
                    del self._hits[k]
                while len(self._hits) >= self.max_keys:
                    self._hits.popitem(last=False)

            dq: collections.deque[float] = collections.deque([now])
            self._hits[key] = dq


# ---------------------------------------------------------------- SSRF-safe HTTPS Open Targets client


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise UpstreamFetchError(f"upstream HTTP redirect ({code}) refused")


def _is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        if _is_blocked_ip(ip_obj.ipv4_mapped):
            return True
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or (isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NETWORK)
    )


def validate_ot_api_url(url: str, *, allow_insecure_local_for_tests: bool = False) -> str:
    """Validate Open Targets GraphQL endpoint URL against SSRF and insecure schemes."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("ot_api_url must be a non-empty URL")
    clean = url.strip()
    parsed = urllib.parse.urlsplit(clean)
    if parsed.username or parsed.password:
        raise ValueError("ot_api_url must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("ot_api_url must not contain query string or fragment")
    hostname = parsed.hostname
    if not hostname:
        raise ValueError("ot_api_url missing hostname")

    if not allow_insecure_local_for_tests:
        if parsed.scheme != "https":
            raise ValueError(f"ot_api_url must use https://, got {parsed.scheme!r}")
        if hostname.lower() in {"localhost", "localhost.localdomain"} or hostname.lower().endswith(".local"):
            raise ValueError(f"ot_api_url hostname refused: {hostname!r}")
        try:
            ip_lit = ipaddress.ip_address(hostname)
        except ValueError:
            ip_lit = None
        if ip_lit is not None and _is_blocked_ip(ip_lit):
            raise ValueError(f"ot_api_url IP address refused: {hostname!r}")
    else:
        if parsed.scheme not in {"http", "https"}:
            raise ValueError(f"ot_api_url must use http/https, got {parsed.scheme!r}")
    return clean


_DNS_MAX_WORKERS = 4
_DNS_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=_DNS_MAX_WORKERS,
    thread_name_prefix="a4b-ot-dns",
)
_DNS_INFLIGHT_SEM = threading.BoundedSemaphore(_DNS_MAX_WORKERS)

_PINNED_CONNECT_ADDRS: contextvars.ContextVar[list[tuple[int, int, int, str]] | None] = contextvars.ContextVar(
    "a4b_ot_pinned_connect_addrs",
    default=None,
)


def _assert_host_public_dns(
    hostname: str,
    *,
    port: int | None = None,
    timeout_s: float | None = None,
) -> list[tuple[int, int, int, str]]:
    getaddrinfo_fn = socket.getaddrinfo
    if timeout_s is None:
        try:
            infos = getaddrinfo_fn(hostname, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise UpstreamFetchError(f"failed to resolve upstream host: {exc}") from exc
    else:
        if not _DNS_INFLIGHT_SEM.acquire(blocking=False):
            raise UpstreamTimeoutError("upstream DNS resolution timed out")

        permit_lock = threading.Lock()
        permit_released = False

        def _release_permit() -> None:
            nonlocal permit_released
            with permit_lock:
                if not permit_released:
                    permit_released = True
                    _DNS_INFLIGHT_SEM.release()

        def _resolve() -> list[Any]:
            try:
                return getaddrinfo_fn(hostname, port, type=socket.SOCK_STREAM)
            finally:
                _release_permit()

        try:
            fut = _DNS_EXECUTOR.submit(_resolve)
        except Exception as exc:
            _release_permit()
            raise UpstreamFetchError(f"failed to schedule upstream DNS lookup: {exc}") from exc
        try:
            infos = fut.result(timeout=max(0.001, float(timeout_s)))
        except concurrent.futures.TimeoutError as exc:
            if fut.cancel():
                _release_permit()
            raise UpstreamTimeoutError("upstream DNS resolution timed out") from exc
        except OSError as exc:
            raise UpstreamFetchError(f"failed to resolve upstream host: {exc}") from exc
    if not infos:
        raise UpstreamFetchError("upstream host resolved to zero addresses")
    validated: list[tuple[int, int, int, str]] = []
    for fam, kind, proto, _canon, sockaddr in infos:
        raw_ip = sockaddr[0]
        if "%" in raw_ip:
            raw_ip = raw_ip.split("%", 1)[0]
        ip_obj = ipaddress.ip_address(raw_ip)
        if _is_blocked_ip(ip_obj):
            raise UpstreamFetchError("upstream host resolved to non-public IP address")
        validated.append((fam, kind, proto, str(ip_obj)))
    return validated


def _force_shutdown_socket(sock: socket.socket) -> None:
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:
        pass


class _DeadlineWatchdog:
    """Bounds the full wall-clock duration of an HTTP request (connect, headers, 100-Continue, body, trailers)."""

    def __init__(self, deadline: float) -> None:
        self.deadline = deadline
        self.timed_out = threading.Event()
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._closed = False
        rem = max(0.001, deadline - time.monotonic())
        self._timer = threading.Timer(rem, self.trip)
        self._timer.daemon = True
        self._timer.start()

    def attach(self, sock: socket.socket) -> None:
        with self._lock:
            if self._closed:
                return
            if self.timed_out.is_set() or time.monotonic() >= self.deadline:
                self.timed_out.set()
                _force_shutdown_socket(sock)
                return
            self._sock = sock

    def trip(self) -> None:
        with self._lock:
            if self._closed:
                return
            self.timed_out.set()
            sock = self._sock
            self._sock = None
        if sock is not None:
            _force_shutdown_socket(sock)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._sock = None
        self._timer.cancel()


_ACTIVE_WATCHDOG: contextvars.ContextVar[_DeadlineWatchdog | None] = contextvars.ContextVar(
    "a4b_ot_deadline_watchdog",
    default=None,
)


def _open_watched_socket(
    conn: http.client.HTTPConnection,
    pinned: list[tuple[int, int, int, str]],
) -> socket.socket:
    wd = _ACTIVE_WATCHDOG.get()
    last_err: OSError | None = None
    for fam, socktype, proto, ip_str in pinned:
        if wd is not None and (wd.timed_out.is_set() or time.monotonic() >= wd.deadline):
            raise TimeoutError("upstream Open Targets connect timed out")
        sock = socket.socket(fam, socktype, proto)
        try:
            op_t = conn.timeout
            if wd is not None:
                rem = wd.deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("upstream Open Targets connect timed out")
                op_t = rem if op_t is socket._GLOBAL_DEFAULT_TIMEOUT or op_t is None else min(float(op_t), rem)
                wd.attach(sock)
            if op_t is not socket._GLOBAL_DEFAULT_TIMEOUT and op_t is not None:
                sock.settimeout(max(0.001, float(op_t)))
            if conn.source_address:
                sock.bind(conn.source_address)
            sock.connect((ip_str, conn.port))
            return sock
        except OSError as exc:
            last_err = exc
            try:
                sock.close()
            except OSError:
                pass
            if wd is not None and wd.timed_out.is_set():
                raise TimeoutError("upstream Open Targets connect timed out") from exc
    if last_err is not None:
        raise last_err
    raise OSError("no resolved upstream addresses available")


class _WatchedHTTPConnection(http.client.HTTPConnection):
    def connect(self) -> None:
        pinned = _PINNED_CONNECT_ADDRS.get()
        if pinned:
            self.sock = _open_watched_socket(self, pinned)
            return
        super().connect()
        wd = _ACTIVE_WATCHDOG.get()
        if wd is not None and self.sock is not None:
            wd.attach(self.sock)


class _WatchedHTTPSConnection(http.client.HTTPSConnection):
    def connect(self) -> None:
        pinned = _PINNED_CONNECT_ADDRS.get()
        if pinned:
            self.sock = _open_watched_socket(self, pinned)
        else:
            http.client.HTTPConnection.connect(self)
            wd = _ACTIVE_WATCHDOG.get()
            if wd is not None and self.sock is not None:
                wd.attach(self.sock)
        server_hostname = self._tunnel_host if self._tunnel_host else self.host
        self.sock = self._context.wrap_socket(self.sock, server_hostname=server_hostname)
        wd = _ACTIVE_WATCHDOG.get()
        if wd is not None and self.sock is not None:
            wd.attach(self.sock)


class _WatchedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: Any) -> Any:
        return self.do_open(_WatchedHTTPConnection, req)


class _WatchedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: Any) -> Any:
        return self.do_open(_WatchedHTTPSConnection, req, context=self._context)


class _RequestByteBudget:
    """Per-request cumulative raw upstream response byte budget."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = int(max_bytes)
        self.used_bytes = 0
        self._lock = threading.Lock()

    def remaining(self) -> int:
        with self._lock:
            return max(0, self.max_bytes - self.used_bytes)

    def consume(self, n_bytes: int) -> None:
        with self._lock:
            self.used_bytes += int(n_bytes)
            if self.used_bytes > self.max_bytes:
                raise UpstreamFetchError(
                    f"cumulative upstream response bytes exceeded {self.max_bytes} byte budget"
                )


_REQUEST_BYTE_BUDGET: contextvars.ContextVar[_RequestByteBudget | None] = contextvars.ContextVar(
    "a4b_ot_request_byte_budget",
    default=None,
)


def _query_byte_cap(query: str, default_cap: int) -> int:
    if "meta {" in query:
        return min(default_cap, MAX_META_RESPONSE_BYTES)
    if "associatedTargets" in query:
        return min(default_cap, MAX_ASSOC_RESPONSE_BYTES)
    if "drugAndClinicalCandidates" in query:
        return min(default_cap, MAX_DRUGS_RESPONSE_BYTES)
    if "baselineExpression" in query:
        return min(default_cap, MAX_EXPRESSION_RESPONSE_BYTES)
    return default_cap


def _read_bounded_http_body(
    resp: Any,
    max_bytes: int,
    *,
    deadline: float | None = None,
    per_op_timeout: float | None = None,
) -> bytes:
    chunks: list[bytes] = []
    total = 0
    sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
    read_fn = getattr(resp, "read1", resp.read)
    while True:
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise UpstreamTimeoutError("upstream Open Targets response timed out")
            if sock is not None:
                try:
                    op_t = min(per_op_timeout, rem) if per_op_timeout is not None else rem
                    sock.settimeout(max(0.001, op_t))
                except OSError:
                    pass
        chunk = read_fn(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise UpstreamFetchError(f"upstream response exceeded {max_bytes} byte cap")
        chunks.append(chunk)
    return b"".join(chunks)


def make_http_ot_fetcher(
    api_url: str,
    *,
    allow_insecure_local_for_tests: bool = False,
    max_response_bytes: int = MAX_UPSTREAM_RESPONSE_BYTES,
) -> UpstreamFetcher:
    """Create a redirect-free, proxy-free, SSRF-checked, size- and deadline-bounded GraphQL POST fetcher."""
    validated_url = validate_ot_api_url(api_url, allow_insecure_local_for_tests=allow_insecure_local_for_tests)
    parsed_url = urllib.parse.urlsplit(validated_url)
    hostname = parsed_url.hostname or ""
    target_port = parsed_url.port or (443 if parsed_url.scheme == "https" else 80)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
        _WatchedHTTPHandler(),
        _WatchedHTTPSHandler(),
    )

    def _fetch(query: str, variables: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        per_op = float(timeout_s)
        if per_op <= 0:
            raise UpstreamTimeoutError("upstream Open Targets request timed out")
        call_deadline = time.monotonic() + per_op

        per_call_cap = _query_byte_cap(query, max_response_bytes)
        budget = _REQUEST_BYTE_BUDGET.get()
        if budget is not None:
            rem_bytes = budget.remaining()
            if rem_bytes <= 0:
                raise UpstreamFetchError(
                    f"cumulative upstream response bytes exceeded {budget.max_bytes} byte budget"
                )
            call_cap = min(per_call_cap, rem_bytes)
        else:
            call_cap = per_call_cap

        body = json.dumps({"query": query, "variables": variables}, allow_nan=False).encode("utf-8")
        req = urllib.request.Request(
            validated_url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": OT_USER_AGENT,
            },
            method="POST",
        )
        wd = _DeadlineWatchdog(call_deadline)
        wd_token = _ACTIVE_WATCHDOG.set(wd)
        pinned_token: contextvars.Token[list[tuple[int, int, int, str]] | None] | None = None
        try:
            pinned_addrs: list[tuple[int, int, int, str]] | None = None
            if not allow_insecure_local_for_tests:
                rem_dns = call_deadline - time.monotonic()
                if rem_dns <= 0:
                    raise UpstreamTimeoutError("upstream Open Targets request timed out")
                pinned_addrs = _assert_host_public_dns(hostname, port=target_port, timeout_s=rem_dns)
            pinned_token = _PINNED_CONNECT_ADDRS.set(pinned_addrs)
            rem = call_deadline - time.monotonic()
            if rem <= 0:
                raise UpstreamTimeoutError("upstream Open Targets request timed out")
            with opener.open(req, timeout=max(0.001, min(per_op, rem))) as resp:
                status = int(getattr(resp, "status", 200))
                if status != 200:
                    raise UpstreamFetchError(f"unexpected upstream HTTP status {status}")
                raw = _read_bounded_http_body(
                    resp,
                    call_cap,
                    deadline=call_deadline,
                    per_op_timeout=per_op,
                )
            if wd.timed_out.is_set():
                raise UpstreamTimeoutError("upstream Open Targets request timed out")
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            exc.close()
            if wd.timed_out.is_set():
                raise UpstreamTimeoutError("upstream Open Targets request timed out") from exc
            if code == 429:
                raise RateLimitExceededError("upstream Open Targets API rate limited", retry_after=5) from exc
            raise UpstreamFetchError(f"upstream Open Targets HTTP {code}") from exc
        except TimeoutError as exc:
            raise UpstreamTimeoutError("upstream Open Targets request timed out") from exc
        except urllib.error.URLError as exc:
            if wd.timed_out.is_set() or isinstance(exc.reason, TimeoutError):
                raise UpstreamTimeoutError("upstream Open Targets request timed out") from exc
            raise UpstreamFetchError(f"upstream Open Targets request failed: {exc.reason}") from exc
        except (OSError, http.client.HTTPException) as exc:
            if wd.timed_out.is_set():
                raise UpstreamTimeoutError("upstream Open Targets request timed out") from exc
            raise UpstreamFetchError(f"upstream Open Targets connection failed: {exc}") from exc
        except ValueError as exc:
            if wd.timed_out.is_set():
                raise UpstreamTimeoutError("upstream Open Targets request timed out") from exc
            raise
        finally:
            if pinned_token is not None:
                _PINNED_CONNECT_ADDRS.reset(pinned_token)
            wd.close()
            _ACTIVE_WATCHDOG.reset(wd_token)

        if budget is not None:
            budget.consume(len(raw))

        if raw.count(b"{") + raw.count(b"[") > MAX_JSON_CONTAINERS or raw.count(b",") > MAX_JSON_COMMAS:
            raise UpstreamFetchError("upstream Open Targets JSON exceeded structural complexity cap")

        try:
            doc = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise UpstreamFetchError(f"malformed JSON from Open Targets: {exc}") from exc
        finally:
            del raw
        if not isinstance(doc, dict):
            raise UpstreamFetchError("Open Targets response is not a JSON object")
        if doc.get("errors"):
            raise UpstreamFetchError("Open Targets returned GraphQL errors")
        if not isinstance(doc.get("data"), dict):
            raise UpstreamFetchError("Open Targets response missing data object")
        return doc

    return _fetch


# ---------------------------------------------------------------- Raw / GraphQL -> Open-Core View


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise UpstreamTimeoutError("Open Targets fetch exceeded total time budget")


def _serialize_disease_json(payload: dict[str, Any]) -> bytes:
    assert_no_quote_fields(payload)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _extract_release_from_meta(meta_doc: dict[str, Any]) -> str:
    try:
        dv = meta_doc["data"]["meta"]["dataVersion"]
        year = str(dv["year"]).zfill(2)
        month = str(dv["month"]).zfill(2)
        iteration = dv.get("iteration")
        rel = f"{year}.{month}" + (f".{iteration}" if iteration not in (None, "", 0, "0") else "")
    except (KeyError, TypeError, AttributeError) as exc:
        raise UpstreamFetchError(f"malformed Open Targets meta.dataVersion: {exc}") from exc
    if not RELEASE_RE.fullmatch(rel):
        raise UpstreamFetchError(f"invalid Open Targets release string {rel!r}")
    return rel


def _built_json_bytes(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))


class _BuiltPayloadBudget:
    """Incremental byte cap enforced as a disease view is constructed (before full-view serialization)."""

    def __init__(self, max_bytes: int = MAX_DISEASE_PAYLOAD_BYTES) -> None:
        self.max_bytes = int(max_bytes)
        self.used_bytes = 0

    def add(self, obj: Any) -> int:
        sz = _built_json_bytes(obj) + 1
        self.used_bytes += sz
        if self.used_bytes > self.max_bytes:
            raise UpstreamFetchError("disease payload exceeds maximum allowed size")
        return sz


def _extract_associations_open_core(
    clean_id: str,
    *,
    release: str,
    assoc_doc: dict[str, Any],
    table: dict[str, dict[str, str]],
    allowed: set[str],
    forbidden_lower: set[str],
    top_expression_genes: int = 0,
    built_budget: _BuiltPayloadBudget | None = None,
    deadline: float | None = None,
) -> tuple[str, int, int, list[dict[str, Any]], set[str], list[str]]:
    disease_assoc = (assoc_doc.get("data") or {}).get("disease")
    if disease_assoc is None:
        raise DiseaseNotFoundError(f"Open Targets has no disease {clean_id}")
    if not isinstance(disease_assoc, dict):
        raise UpstreamFetchError("associations.data.disease must be an object")
    returned_id = disease_assoc.get("id")
    if returned_id is not None and returned_id != clean_id:
        raise UpstreamFetchError(f"Open Targets returned mismatched disease id {returned_id!r} != {clean_id!r}")
    raw_disease_name = disease_assoc.get("name")
    if not isinstance(raw_disease_name, str) or not raw_disease_name.strip():
        raise UpstreamFetchError("associations.data.disease missing name")
    disease_name = raw_disease_name.strip()

    at = disease_assoc.get("associatedTargets")
    if not isinstance(at, dict) or not isinstance(at.get("rows"), list) or type(at.get("count")) is not int or at["count"] < 0:
        raise UpstreamFetchError("malformed associatedTargets payload")
    assoc_total_count = int(at["count"])
    assoc_rows = at["rows"]
    if len(assoc_rows) > DEFAULT_MAX_ROWS:
        raise UpstreamFetchError(
            f"associatedTargets returned {len(assoc_rows)} rows exceeding limit {DEFAULT_MAX_ROWS}"
        )
    if assoc_total_count <= DEFAULT_MAX_ROWS and len(assoc_rows) != assoc_total_count:
        raise UpstreamFetchError(
            f"associatedTargets row count mismatch: {len(assoc_rows)} != {assoc_total_count}"
        )
    if len(assoc_rows) > assoc_total_count or (assoc_total_count > 0 and not assoc_rows):
        raise UpstreamFetchError("associatedTargets returned inconsistent row count")

    genes_out: list[dict[str, Any]] = []
    seen_genes: set[str] = set()
    used_sources: set[str] = set()
    overall_targets: list[tuple[float, str]] = []

    for idx, row in enumerate(assoc_rows):
        _check_deadline(deadline)
        if not isinstance(row, dict):
            raise UpstreamFetchError(f"associatedTargets.rows[{idx}] must be an object")
        target = row.get("target")
        if not isinstance(target, dict):
            raise UpstreamFetchError(f"associatedTargets.rows[{idx}] missing target")
        gid = target.get("id")
        if not isinstance(gid, str) or not ENSEMBL_GENE_RE.fullmatch(gid):
            raise UpstreamFetchError(f"invalid Ensembl gene ID {gid!r}")
        if gid in seen_genes:
            raise UpstreamFetchError(f"duplicate associated target {gid!r}")
        seen_genes.add(gid)
        raw_symbol = target.get("approvedSymbol")
        if not isinstance(raw_symbol, str) or not raw_symbol.strip():
            raise UpstreamFetchError(f"associatedTargets.rows[{idx}] missing approvedSymbol")
        symbol = raw_symbol.strip()

        overall_score = _validate_finite_prob(row.get("score"), f"associatedTargets[{idx}].score")
        overall_targets.append((overall_score, gid))
        dt_scores = row.get("datatypeScores")
        if not isinstance(dt_scores, list):
            raise UpstreamFetchError(f"associatedTargets[{idx}].datatypeScores must be a list")
        ds_scores = row.get("datasourceScores")
        if not isinstance(ds_scores, list) or not ds_scores:
            raise UpstreamFetchError(f"associatedTargets[{idx}].datasourceScores must be a non-empty list")

        open_sources_for_gene: list[dict[str, Any]] = []
        all_datasources_open_core = True
        seen_ds_for_gene: set[str] = set()

        for s_idx, ds_item in enumerate(ds_scores):
            _check_deadline(deadline)
            if not isinstance(ds_item, dict):
                raise UpstreamFetchError(f"associatedTargets[{idx}].datasourceScores[{s_idx}] must be an object")
            sid = ds_item.get("id")
            if not isinstance(sid, str) or not DATASOURCE_ID_RE.fullmatch(sid) or sid == "open_targets":
                raise UpstreamFetchError(f"invalid datasource id {sid!r}")
            if sid in seen_ds_for_gene:
                raise UpstreamFetchError(f"duplicate datasource {sid!r} for {gid}")
            seen_ds_for_gene.add(sid)
            score_val = _validate_finite_prob(ds_item.get("score"), f"datasourceScores[{sid}].score")

            if _is_open_core_source(sid, allowed, forbidden_lower):
                used_sources.add(sid)
                open_sources_for_gene.append(
                    {
                        "source": sid,
                        "source_name": _source_display_name(sid, table),
                        "licence": table[sid]["licence_as_read"],
                        "layer": "open_core",
                        "score": score_val,
                        "release": release,
                    }
                )
            else:
                all_datasources_open_core = False

        if not open_sources_for_gene:
            continue

        single_best = max(open_sources_for_gene, key=lambda x: (x["score"], x["source"]))
        if all_datasources_open_core:
            used_sources.add("open_targets")
            open_sources_for_gene.append(
                {
                    "source": "open_targets",
                    "source_name": _source_display_name("open_targets", table),
                    "licence": table["open_targets"]["licence_as_read"],
                    "layer": "open_core",
                    "score": overall_score,
                    "release": release,
                    "combines_datasources": sorted(seen_ds_for_gene),
                }
            )

        open_sources_for_gene.sort(key=lambda x: (-x["score"], x["source"]))
        gene_entry = {
            "gene_id": gid,
            "symbol": symbol,
            "order_score": single_best["score"],
            "order_source": single_best["source"],
            "order_source_name": single_best["source_name"],
            "sources": open_sources_for_gene,
        }
        if built_budget is not None:
            built_budget.add(gene_entry)
        genes_out.append(gene_entry)

    genes_out.sort(key=lambda g: (-float(g["order_score"]), g["gene_id"]))
    for rank_idx, g in enumerate(genes_out, start=1):
        g["rank"] = rank_idx

    top_expr_gene_ids: list[str] = []
    if top_expression_genes > 0:
        kept_genes = {g["gene_id"] for g in genes_out}
        ranked = sorted(overall_targets, key=lambda item: (-item[0], item[1]))[:top_expression_genes]
        top_expr_gene_ids = [gid for _score, gid in ranked if gid in kept_genes]

    return disease_name, assoc_total_count, len(assoc_rows), genes_out, used_sources, top_expr_gene_ids


def _extract_drugs_open_core(
    clean_id: str,
    *,
    drugs_doc: dict[str, Any],
    table: dict[str, dict[str, str]],
    allowed: set[str],
    forbidden_lower: set[str],
    built_budget: _BuiltPayloadBudget | None = None,
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], set[str]]:
    # Drugs: keep only open_core clinical report providers (mechanismsOfAction are ChEMBL share_alike -> excluded)
    disease_drugs = (drugs_doc.get("data") or {}).get("disease")
    if disease_drugs is None or not isinstance(disease_drugs, dict):
        raise UpstreamFetchError("drugs.data.disease missing")
    drugs_returned_id = disease_drugs.get("id")
    if drugs_returned_id is not None and drugs_returned_id != clean_id:
        raise UpstreamFetchError(
            f"Open Targets drugs returned mismatched disease id {drugs_returned_id!r} != {clean_id!r}"
        )
    dc = disease_drugs.get("drugAndClinicalCandidates")
    if not isinstance(dc, dict) or not isinstance(dc.get("rows"), list) or type(dc.get("count")) is not int or dc["count"] < 0:
        raise UpstreamFetchError("malformed drugAndClinicalCandidates payload")
    drug_rows = dc["rows"]
    if len(drug_rows) > DEFAULT_MAX_ROWS:
        raise UpstreamFetchError(
            f"drugAndClinicalCandidates returned {len(drug_rows)} rows exceeding limit {DEFAULT_MAX_ROWS}"
        )
    if dc["count"] <= DEFAULT_MAX_ROWS and len(drug_rows) != dc["count"]:
        raise UpstreamFetchError(f"drugAndClinicalCandidates count mismatch: {len(drug_rows)} != {dc['count']}")
    if len(drug_rows) > dc["count"] or (dc["count"] > 0 and not drug_rows):
        raise UpstreamFetchError("drugAndClinicalCandidates returned inconsistent row count")

    direct_allowed = allowed - {"open_targets"}
    used_sources: set[str] = set()
    drug_meta: dict[str, tuple[str, str]] = {}
    drug_stages: dict[str, dict[str, set[str]]] = collections.defaultdict(lambda: collections.defaultdict(set))
    seen_report_groups: set[tuple[str, str, tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = set()
    seen_moa_keys: set[tuple[str, str, str, str]] = set()

    for idx, cand in enumerate(drug_rows):
        _check_deadline(deadline)
        if not isinstance(cand, dict) or not isinstance(cand.get("drug"), dict):
            raise UpstreamFetchError(f"drugAndClinicalCandidates.rows[{idx}] malformed")
        drug_obj = cand["drug"]
        raw_did = drug_obj.get("id")
        if not isinstance(raw_did, str) or not raw_did or raw_did != raw_did.strip():
            raise UpstreamFetchError(f"drugAndClinicalCandidates.rows[{idx}] invalid drug.id")
        did = raw_did
        raw_name = drug_obj.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise UpstreamFetchError(f"drug {did} missing valid drug.name")
        if "clinicalReports" not in cand or not isinstance(cand["clinicalReports"], list):
            raise UpstreamFetchError(f"drug {did} clinicalReports must be a list")
        reports = cand["clinicalReports"]

        # Validate mechanismsOfAction strictly to match src/a4b/imports.py parity.
        moa_container = drug_obj.get("mechanismsOfAction")
        if moa_container is not None:
            if not isinstance(moa_container, dict):
                raise UpstreamFetchError(f"drug {did} mechanismsOfAction must be an object or null")
            if "rows" in moa_container:
                raw_moa_rows = moa_container["rows"]
                if raw_moa_rows is not None and not isinstance(raw_moa_rows, list):
                    raise UpstreamFetchError(f"drug {did} mechanismsOfAction.rows must be a list or null")
                moa_rows = raw_moa_rows or []
            elif moa_container:
                raise UpstreamFetchError(f"drug {did} mechanismsOfAction missing rows")
            else:
                moa_rows = []
        else:
            moa_rows = []

        for m_idx, moa in enumerate(moa_rows):
            _check_deadline(deadline)
            if not isinstance(moa, dict):
                raise UpstreamFetchError(f"drug {did} mechanismsOfAction.rows[{m_idx}] must be an object")
            if "targets" not in moa or not isinstance(moa["targets"], list):
                raise UpstreamFetchError(f"drug {did} mechanismsOfAction.rows[{m_idx}] missing targets list")
            if "references" not in moa or (moa["references"] is not None and not isinstance(moa["references"], list)):
                raise UpstreamFetchError(f"drug {did} mechanismsOfAction.rows[{m_idx}] invalid references")
            if "actionType" not in moa or (moa["actionType"] is not None and not isinstance(moa["actionType"], str)):
                raise UpstreamFetchError(f"drug {did} mechanismsOfAction.rows[{m_idx}] invalid actionType")
            if "mechanismOfAction" not in moa or (
                moa["mechanismOfAction"] is not None and not isinstance(moa["mechanismOfAction"], str)
            ):
                raise UpstreamFetchError(f"drug {did} mechanismsOfAction.rows[{m_idx}] invalid mechanismOfAction")
            for ref in moa["references"] or []:
                if not isinstance(ref, dict) or "source" not in ref or (
                    ref["source"] is not None and not isinstance(ref["source"], str)
                ):
                    raise UpstreamFetchError(f"drug {did} mechanismsOfAction reference missing valid source")
                if ref["source"] == "PubMed":
                    ref_ids = ref.get("ids")
                    if "ids" not in ref or not isinstance(ref_ids, list) or any(
                        i is not None and not isinstance(i, str) for i in ref_ids
                    ):
                        raise UpstreamFetchError(f"drug {did} PubMed reference has invalid ids")
            rel_src = moa["actionType"] or "mechanismOfAction"
            moa_detail = json.dumps(
                {"mechanismOfAction": moa["mechanismOfAction"], "actionType": moa["actionType"]}
            )
            for t in moa["targets"]:
                if not isinstance(t, dict):
                    raise UpstreamFetchError(f"drug {did} mechanismsOfAction target must be an object")
                tid = t.get("id")
                tsym = t.get("approvedSymbol")
                if not isinstance(tid, str) or not tid.strip() or not isinstance(tsym, str) or not tsym.strip():
                    raise UpstreamFetchError(f"drug {did} mechanismsOfAction target missing id or approvedSymbol")
                moa_key = (did, tid, rel_src, moa_detail)
                if moa_key in seen_moa_keys:
                    raise UpstreamFetchError(f"duplicate drug {did!r} mechanismOfAction assertion for {tid!r}")
                seen_moa_keys.add(moa_key)

        by_provider_items: dict[str, list[tuple[str, str, str]]] = collections.defaultdict(list)
        for rep in reports:
            _check_deadline(deadline)
            if not isinstance(rep, dict):
                raise UpstreamFetchError(f"drug {did} clinicalReport entry must be an object")
            provider = normalise_ot_drug_provider(rep.get("provider"))
            if provider == "open_targets":
                raise UpstreamFetchError(
                    f"drug {did} clinicalReport cannot use aggregate provider 'open_targets'"
                )
            stage_val = rep.get("clinicalStage")
            rep_id = rep.get("id")
            rep_source = rep.get("source")
            if (
                not isinstance(stage_val, str)
                or not stage_val.strip()
                or not isinstance(rep_id, str)
                or not rep_id.strip()
                or not isinstance(rep_source, str)
                or not rep_source.strip()
            ):
                raise UpstreamFetchError(f"drug {did} clinicalReport missing required string fields")
            by_provider_items[provider].append((stage_val, rep_id, rep_source))

        for provider, items in by_provider_items.items():
            group_sig = (
                did,
                provider,
                tuple(sorted({st for st, _rid, _src in items})),
                tuple(sorted(rid for _st, rid, _src in items)),
                tuple(sorted({src for _st, _rid, src in items})),
            )
            if group_sig in seen_report_groups:
                raise UpstreamFetchError(f"duplicate clinicalReports group for drug {did!r} provider {provider!r}")
            seen_report_groups.add(group_sig)
            if not provider or not _is_open_core_source(provider, direct_allowed, forbidden_lower):
                continue
            used_sources.add(provider)
            drug_meta.setdefault(did, (raw_name, _safe_drug_name(raw_name)))
            drug_stages[did][provider].update(st for st, _rid, _src in items)

    drugs_out: list[dict[str, Any]] = []
    for did, prov_map in drug_stages.items():
        _check_deadline(deadline)
        raw_name, safe_name = drug_meta[did]
        links: list[dict[str, Any]] = []
        for prov, stages in sorted(prov_map.items()):
            sorted_stages = sorted(stages)
            links.append(
                {
                    "source": prov,
                    "source_name": _source_display_name(prov, table),
                    "licence": table[prov]["licence_as_read"],
                    "layer": "open_core",
                    "stages": sorted_stages,
                    "stage_labels": [_STAGE_LABELS.get(st, st.lower().replace("_", " ")) for st in sorted_stages],
                }
            )
        entry = {
            "drug_id": did,
            "name": safe_name,
            "name_as_given": raw_name,
            "in_open_sources": True,
            "disease_links": links,
            "targets": [],
        }
        if built_budget is not None:
            built_budget.add(entry)
        drugs_out.append(entry)

    drugs_out.sort(key=lambda d: (d["name"].lower(), d["drug_id"]))
    return drugs_out, used_sources


def _extract_single_expression_open_core(
    gid: str,
    *,
    edoc: dict[str, Any],
    table: dict[str, dict[str, str]],
    allowed: set[str],
    forbidden_lower: set[str],
    built_budget: _BuiltPayloadBudget | None = None,
    deadline: float | None = None,
) -> tuple[dict[str, Any] | None, set[str]]:
    target_obj = (edoc.get("data") or {}).get("target")
    if not isinstance(target_obj, dict):
        raise UpstreamFetchError(f"expression response missing target for {gid}")
    be = target_obj.get("baselineExpression")
    if not isinstance(be, dict) or not isinstance(be.get("rows"), list) or type(be.get("count")) is not int or be["count"] < 0:
        raise UpstreamFetchError(f"expression response missing baselineExpression for {gid}")
    be_count = int(be["count"])
    if len(be["rows"]) > DEFAULT_MAX_ROWS:
        raise UpstreamFetchError(
            f"baselineExpression for {gid} returned {len(be['rows'])} rows exceeding limit {DEFAULT_MAX_ROWS}"
        )
    if len(be["rows"]) != be_count:
        raise UpstreamFetchError(
            f"baselineExpression row count mismatch for {gid}: {len(be['rows'])} != {be_count}"
        )
    raw_symbol = target_obj.get("approvedSymbol")
    if not isinstance(raw_symbol, str) or not raw_symbol.strip():
        raise UpstreamFetchError(f"expression response missing approvedSymbol for {gid}")
    symbol = raw_symbol.strip()

    used_sources: set[str] = set()
    groups: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
    for r_idx, row in enumerate(be["rows"]):
        _check_deadline(deadline)
        if not isinstance(row, dict):
            raise UpstreamFetchError(f"expression row {gid}[{r_idx}] must be an object")
        ds = row.get("datasourceId")
        if not isinstance(ds, str) or not ds.strip():
            raise UpstreamFetchError(f"expression row {gid}[{r_idx}] missing valid datasourceId")
        if "tissueBiosampleFromSource" not in row or (
            row["tissueBiosampleFromSource"] is not None and not isinstance(row["tissueBiosampleFromSource"], str)
        ):
            raise UpstreamFetchError(f"expression row {gid}[{r_idx}] invalid tissueBiosampleFromSource")
        if "median" not in row:
            raise UpstreamFetchError(f"expression row {gid}[{r_idx}] missing median")
        if row["median"] is None:
            continue
        val = _validate_finite_nonneg(row["median"], f"expression {gid}[{r_idx}].median")
        if "unit" not in row or not isinstance(row["unit"], str):
            raise UpstreamFetchError(f"expression row {gid}[{r_idx}] missing valid unit")
        if "datatypeId" not in row or not isinstance(row["datatypeId"], str):
            raise UpstreamFetchError(f"expression row {gid}[{r_idx}] missing valid datatypeId")
        if "celltypeBiosampleFromSource" not in row or (
            row["celltypeBiosampleFromSource"] is not None and not isinstance(row["celltypeBiosampleFromSource"], str)
        ):
            raise UpstreamFetchError(f"expression row {gid}[{r_idx}] invalid celltypeBiosampleFromSource")
        if "tissueBiosample" not in row or (
            row["tissueBiosample"] is not None and not isinstance(row["tissueBiosample"], dict)
        ):
            raise UpstreamFetchError(f"expression row {gid}[{r_idx}] invalid tissueBiosample")
        if "celltypeBiosample" not in row or (
            row["celltypeBiosample"] is not None and not isinstance(row["celltypeBiosample"], dict)
        ):
            raise UpstreamFetchError(f"expression row {gid}[{r_idx}] invalid celltypeBiosample")
        tissue = row["tissueBiosample"] or {}
        cell = row["celltypeBiosample"] or {}
        for bdict in (tissue, cell):
            for bfield in ("biosampleId", "biosampleName"):
                bval = bdict.get(bfield)
                if bval is not None and not isinstance(bval, str):
                    raise UpstreamFetchError(f"expression row {gid}[{r_idx}] invalid {bfield}")
        if not _is_open_core_source(ds, allowed, forbidden_lower):
            continue
        unit = row["unit"].strip() or "unit not given"
        used_sources.add(ds)
        groups[(ds, unit)].append(
            {
                "tissue_id": _normalise_curie(tissue.get("biosampleId")),
                "tissue": tissue.get("biosampleName") or row.get("tissueBiosampleFromSource"),
                "tissue_from_source": row.get("tissueBiosampleFromSource"),
                "cell_type_id": _normalise_curie(cell.get("biosampleId")),
                "cell_type": cell.get("biosampleName") or row.get("celltypeBiosampleFromSource"),
                "cell_type_from_source": row.get("celltypeBiosampleFromSource"),
                "value": val,
            }
        )

    if not groups:
        return None, used_sources
    by_source = []
    for (src, unit), rows_grp in sorted(groups.items()):
        cell_rows = sorted(
            (r for r in rows_grp if r["cell_type_id"] is not None or r["cell_type_from_source"] is not None),
            key=lambda r: -r["value"],
        )[:5]
        tissue_rows = sorted(
            (r for r in rows_grp if r["cell_type_id"] is None and r["cell_type_from_source"] is None),
            key=lambda r: -r["value"],
        )[:5]
        by_source.append(
            {
                "source": src,
                "source_name": _source_display_name(src, table),
                "licence": table[src]["licence_as_read"],
                "layer": "open_core",
                "unit": unit,
                "n_rows": len(rows_grp),
                "top_tissues": tissue_rows,
                "top_cell_types": cell_rows,
            }
        )
    expr_entry = {"gene_id": gid, "symbol": symbol, "by_source": by_source}
    if built_budget is not None:
        built_budget.add(expr_entry)
    return expr_entry, used_sources


def _assemble_open_core_payload(
    clean_id: str,
    *,
    release: str,
    disease_name: str,
    assoc_total_count: int,
    assoc_rows_count: int,
    genes_out: list[dict[str, Any]],
    drugs_out: list[dict[str, Any]],
    expression_out: list[dict[str, Any]],
    used_sources: set[str],
    table: dict[str, dict[str, str]],
    allowed: set[str],
    forbidden_lower: set[str],
    view_origin: str,
    reviewed: bool,
    cached: bool,
    origin_label: str,
    deadline: float | None = None,
) -> dict[str, Any]:
    _check_deadline(deadline)
    sources_out = [
        {
            "source": sid,
            "source_name": _source_display_name(sid, table),
            "licence": table[sid]["licence_as_read"],
            "layer": "open_core",
            "url": table[sid]["url"],
            "note": table[sid].get("note") or "",
        }
        for sid in sorted(used_sources, key=lambda s: _source_display_name(s, table).lower())
    ]

    payload: dict[str, Any] = {
        "api_version": API_VERSION,
        "disease_id": clean_id,
        "disease_curie": mondo_to_curie(clean_id),
        "disease_name": disease_name,
        "ot_release": release,
        "layer": "open_core",
        "view_origin": view_origin,
        "reviewed": reviewed,
        "cached": cached,
        "origin_label": origin_label,
        "stats": {
            "genes_associated": len(genes_out),
            "drugs": len(drugs_out),
            "claims_from_papers": 0,
            "map_links": 0,
            "expression_genes": len(expression_out),
        },
        "gene_order_basis": GENE_ORDER_BASIS,
        "expression_label": EXPRESSION_LABEL,
        "genes": genes_out,
        "drugs": drugs_out,
        "expression": expression_out,
        "sources": sources_out,
        "map_links": [],
        "truncation": {
            "associated_targets_total": assoc_total_count,
            "associated_targets_truncated": assoc_total_count > assoc_rows_count,
        },
    }
    _assert_strictly_open_core(payload, allowed, forbidden_lower)
    assert_no_quote_fields(payload)
    return payload


def build_open_core_view_from_graphql(
    disease_id: str,
    *,
    release: str,
    assoc_doc: dict[str, Any],
    drugs_doc: dict[str, Any],
    expression_docs: dict[str, dict[str, Any]] | None = None,
    view_origin: str,
    reviewed: bool,
    cached: bool,
    origin_label: str,
    max_payload_bytes: int = MAX_DISEASE_PAYLOAD_BYTES,
) -> dict[str, Any]:
    """Validate upstream GraphQL payloads and apply the exact open_core licence filter."""
    clean_id = validate_mondo_id(disease_id)
    if not RELEASE_RE.fullmatch(release):
        raise UpstreamFetchError(f"invalid release {release!r}")
    table, allowed, forbidden_lower = load_open_core_source_table()
    built_budget = _BuiltPayloadBudget(max_payload_bytes)

    disease_name, assoc_total_count, assoc_rows_count, genes_out, used_sources, _top = _extract_associations_open_core(
        clean_id,
        release=release,
        assoc_doc=assoc_doc,
        table=table,
        allowed=allowed,
        forbidden_lower=forbidden_lower,
        built_budget=built_budget,
    )
    drugs_out, drug_sources = _extract_drugs_open_core(
        clean_id,
        drugs_doc=drugs_doc,
        table=table,
        allowed=allowed,
        forbidden_lower=forbidden_lower,
        built_budget=built_budget,
    )
    used_sources |= drug_sources

    expression_out: list[dict[str, Any]] = []
    if expression_docs:
        gene_rank_lookup = {g["gene_id"]: g["rank"] for g in genes_out}
        ordered_expr_genes = sorted(
            (gid for gid in expression_docs if gid in gene_rank_lookup),
            key=lambda gid: gene_rank_lookup[gid],
        )
        for gid in ordered_expr_genes:
            expr_entry, expr_sources = _extract_single_expression_open_core(
                gid,
                edoc=expression_docs[gid],
                table=table,
                allowed=allowed,
                forbidden_lower=forbidden_lower,
                built_budget=built_budget,
            )
            used_sources |= expr_sources
            if expr_entry is not None:
                expression_out.append(expr_entry)

    return _assemble_open_core_payload(
        clean_id,
        release=release,
        disease_name=disease_name,
        assoc_total_count=assoc_total_count,
        assoc_rows_count=assoc_rows_count,
        genes_out=genes_out,
        drugs_out=drugs_out,
        expression_out=expression_out,
        used_sources=used_sources,
        table=table,
        allowed=allowed,
        forbidden_lower=forbidden_lower,
        view_origin=view_origin,
        reviewed=reviewed,
        cached=cached,
        origin_label=origin_label,
    )


def build_open_core_view_from_views_dir(
    views_dir: Path,
    disease_id: str,
    *,
    view_origin: str = "on_demand_local",
    reviewed: bool = False,
    cached: bool = False,
    origin_label: str = "Local Open Targets open-core release",
) -> dict[str, Any]:
    """Load, checksum-verify, and transform an `open_core_views_v1` folder into the API disease payload."""
    clean_id = validate_mondo_id(disease_id)
    expected_curie = mondo_to_curie(clean_id)
    if views_dir.is_symlink() or not views_dir.is_dir():
        raise UpstreamFetchError(f"invalid local views directory for {clean_id}")

    manifest_raw = _read_regular_file(views_dir / "manifest.json", max_bytes=MAX_VIEW_FILE_BYTES).decode("utf-8")
    manifest = json.loads(manifest_raw, parse_constant=_reject_json_constant)
    if not isinstance(manifest, dict) or manifest.get("format") != "open_core_views_v1" or manifest.get("layer") != "open_core":
        raise UpstreamFetchError("invalid open_core_views_v1 manifest")
    if manifest.get("disease_id") != expected_curie:
        raise UpstreamFetchError("manifest disease_id mismatch")
    release = str(manifest.get("release") or "")
    if not RELEASE_RE.fullmatch(release):
        raise UpstreamFetchError(f"invalid release in manifest: {release!r}")

    sha_map = manifest.get("sha256")
    expected_files = ("edges_open_core.json", "levels_open_core.json", "view_meta.json")
    if not isinstance(sha_map, dict) or set(sha_map) != set(expected_files):
        raise UpstreamFetchError("manifest sha256 keys mismatch")

    actual_entries = {e.name for e in views_dir.iterdir() if e.name != "manifest.json"}
    if actual_entries != set(expected_files):
        raise UpstreamFetchError("unexpected or missing files in local views dir")
    for e in views_dir.iterdir():
        if e.is_symlink() or e.is_dir():
            raise UpstreamFetchError("symlinks and subdirectories refused in local views dir")

    parsed: dict[str, Any] = {}
    for fname in expected_files:
        digest = sha_map[fname]
        if not isinstance(digest, str) or not SHA256_HEX_RE.fullmatch(digest):
            raise UpstreamFetchError(f"invalid sha256 digest for {fname}")
        data = _read_regular_file(views_dir / fname, max_bytes=MAX_VIEW_FILE_BYTES)
        if hashlib.sha256(data).hexdigest() != digest:
            raise UpstreamFetchError(f"sha256 mismatch for {fname}")
        parsed[fname] = json.loads(data.decode("utf-8"), parse_constant=_reject_json_constant)

    edges = parsed["edges_open_core.json"]
    levels = parsed["levels_open_core.json"]
    view_meta = parsed["view_meta.json"]
    if not isinstance(edges, list) or not isinstance(levels, list) or not isinstance(view_meta, dict):
        raise UpstreamFetchError("invalid JSON types in local views dir")
    if view_meta.get("layers") != "open_core":
        raise UpstreamFetchError("view_meta.layers must be 'open_core'")
    if manifest.get("n_edges") != len(edges) or manifest.get("n_levels") != len(levels):
        raise UpstreamFetchError("manifest n_edges/n_levels mismatch")
    try:
        meta_ne = int(view_meta.get("n_edges"))  # type: ignore[arg-type]
        meta_nl = int(view_meta.get("n_levels"))  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise UpstreamFetchError("view_meta n_edges/n_levels invalid") from exc
    if meta_ne != len(edges) or meta_nl != len(levels):
        raise UpstreamFetchError("view_meta n_edges/n_levels mismatch")

    table, allowed, forbidden_lower = load_open_core_source_table()
    direct_allowed = allowed - {"open_targets"}
    used_sources: set[str] = set()
    disease_name = clean_id
    gene_edges: dict[str, dict[str, Any]] = {}
    drugs_by_id: dict[str, dict[str, Any]] = {}

    for idx, row in enumerate(edges):
        if not isinstance(row, dict):
            raise UpstreamFetchError(f"edges[{idx}] must be an object")
        if row.get("licence_layer") != "open_core":
            raise UpstreamFetchError(f"edges[{idx}] has non-open_core licence_layer")
        src = row.get("original_source")
        if not _is_open_core_source(src, allowed, forbidden_lower):
            raise UpstreamFetchError(f"edges[{idx}] uses disallowed source {src!r}")
        used_sources.add(src)
        if src == "open_targets":
            detail_raw = row.get("source_detail")
            if not isinstance(detail_raw, str):
                raise UpstreamFetchError(f"edges[{idx}] open_targets missing source_detail")
            detail = json.loads(detail_raw, parse_constant=_reject_json_constant)
            combines = detail.get("combines_datasources") if isinstance(detail, dict) else None
            if not isinstance(combines, list) or not combines or any(
                not _is_open_core_source(c, direct_allowed, forbidden_lower) for c in combines
            ):
                raise UpstreamFetchError(f"edges[{idx}] open_targets combines non-open_core source")

        if row.get("object_id") == expected_curie and row.get("subject_type") == "gene":
            if row.get("object_name"):
                disease_name = str(row["object_name"])
            gid = str(row.get("subject_id") or "")
            if not ENSEMBL_GENE_RE.fullmatch(gid):
                raise UpstreamFetchError(f"edges[{idx}] invalid gene id {gid!r}")
            score_val = _validate_finite_prob(row.get("score"), f"edges[{idx}].score") if row.get("score") is not None else None
            g_rec = gene_edges.setdefault(
                gid,
                {
                    "gene_id": gid,
                    "symbol": str(row.get("subject_name") or gid),
                    "sources": [],
                },
            )
            src_rec: dict[str, Any] = {
                "source": src,
                "source_name": _source_display_name(src, table),
                "licence": table[src]["licence_as_read"],
                "layer": "open_core",
                "score": score_val,
                "release": str(row.get("release") or release),
            }
            g_rec["sources"].append(src_rec)
        elif row.get("object_id") == expected_curie and row.get("subject_type") == "drug":
            if row.get("object_name"):
                disease_name = str(row["object_name"])
            did = str(row.get("subject_id") or "")
            d_rec = drugs_by_id.setdefault(
                did,
                {
                    "drug_id": did,
                    "name": _safe_drug_name(row.get("subject_name")),
                    "name_as_given": row.get("subject_name"),
                    "in_open_sources": True,
                    "disease_links": [],
                    "targets": [],
                },
            )
            detail_raw = row.get("source_detail")
            stages: list[str] = []
            if isinstance(detail_raw, str):
                detail = json.loads(detail_raw, parse_constant=_reject_json_constant)
                if isinstance(detail, dict) and isinstance(detail.get("clinicalStages"), list):
                    stages = [str(s) for s in detail["clinicalStages"] if isinstance(s, str)]
            d_rec["disease_links"].append(
                {
                    "source": src,
                    "source_name": _source_display_name(src, table),
                    "licence": table[src]["licence_as_read"],
                    "layer": "open_core",
                    "stages": stages,
                    "stage_labels": [_STAGE_LABELS.get(st, st.lower().replace("_", " ")) for st in stages],
                }
            )

    genes_out: list[dict[str, Any]] = []
    for g_rec in gene_edges.values():
        single = [s for s in g_rec["sources"] if s["source"] != "open_targets" and s["score"] is not None]
        best = max(single, key=lambda s: (s["score"], s["source"])) if single else None
        g_rec["sources"].sort(key=lambda s: (s["score"] is None, -(s["score"] or 0.0), s["source"]))
        genes_out.append(
            {
                "gene_id": g_rec["gene_id"],
                "symbol": g_rec["symbol"],
                "order_score": best["score"] if best else None,
                "order_source": best["source"] if best else None,
                "order_source_name": best["source_name"] if best else None,
                "sources": g_rec["sources"],
            }
        )
    genes_out.sort(key=lambda g: (g["order_score"] is None, -(g["order_score"] or 0.0), g["gene_id"]))
    for rank_idx, g in enumerate(genes_out, start=1):
        g["rank"] = rank_idx

    levels_by_gene: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for idx, row in enumerate(levels):
        if not isinstance(row, dict):
            raise UpstreamFetchError(f"levels[{idx}] must be an object")
        if row.get("licence_layer") != "open_core":
            raise UpstreamFetchError(f"levels[{idx}] has non-open_core licence_layer")
        src = row.get("original_source")
        if not _is_open_core_source(src, allowed, forbidden_lower):
            raise UpstreamFetchError(f"levels[{idx}] uses disallowed source {src!r}")
        used_sources.add(src)
        _validate_finite_nonneg(row.get("value"), f"levels[{idx}].value")
        levels_by_gene[str(row.get("feature_id") or "")].append(row)

    expression_out: list[dict[str, Any]] = []
    for g in [g for g in genes_out if g["gene_id"] in levels_by_gene][:DEFAULT_EXPRESSION_GENES]:
        gid = g["gene_id"]
        rows_g = levels_by_gene[gid]
        groups: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
        for r in rows_g:
            groups[(str(r["original_source"]), str(r["unit"]))].append(r)
        by_source = []
        for (src, unit), grp in sorted(groups.items()):
            cell_rows = sorted(
                (r for r in grp if r.get("cell_type_id") is not None or r.get("cell_type_from_source") is not None),
                key=lambda r: -float(r["value"]),
            )[:5]
            tissue_rows = sorted(
                (r for r in grp if r.get("cell_type_id") is None and r.get("cell_type_from_source") is None),
                key=lambda r: -float(r["value"]),
            )[:5]
            by_source.append(
                {
                    "source": src,
                    "source_name": _source_display_name(src, table),
                    "licence": table[src]["licence_as_read"],
                    "layer": "open_core",
                    "unit": unit,
                    "n_rows": len(grp),
                    "top_tissues": [
                        {
                            "tissue_id": r.get("tissue_id"),
                            "tissue": r.get("tissue_name") or r.get("tissue_from_source"),
                            "tissue_from_source": r.get("tissue_from_source"),
                            "value": float(r["value"]),
                        }
                        for r in tissue_rows
                    ],
                    "top_cell_types": [
                        {
                            "tissue_id": r.get("tissue_id"),
                            "tissue": r.get("tissue_name") or r.get("tissue_from_source"),
                            "cell_type_id": r.get("cell_type_id"),
                            "cell_type": r.get("cell_type_name") or r.get("cell_type_from_source"),
                            "value": float(r["value"]),
                        }
                        for r in cell_rows
                    ],
                }
            )
        expression_out.append({"gene_id": gid, "symbol": str(rows_g[0].get("feature_name") or g["symbol"]), "by_source": by_source})

    drugs_out = sorted(drugs_by_id.values(), key=lambda d: (d["name"].lower(), d["drug_id"]))
    sources_out = [
        {
            "source": sid,
            "source_name": _source_display_name(sid, table),
            "licence": table[sid]["licence_as_read"],
            "layer": "open_core",
            "url": table[sid]["url"],
            "note": table[sid].get("note") or "",
        }
        for sid in sorted(used_sources, key=lambda s: _source_display_name(s, table).lower())
    ]

    payload: dict[str, Any] = {
        "api_version": API_VERSION,
        "disease_id": clean_id,
        "disease_curie": expected_curie,
        "disease_name": disease_name,
        "ot_release": release,
        "layer": "open_core",
        "view_origin": view_origin,
        "reviewed": reviewed,
        "cached": cached,
        "origin_label": origin_label,
        "stats": {
            "genes_associated": len(genes_out),
            "drugs": len(drugs_out),
            "claims_from_papers": 0,
            "map_links": 0,
            "expression_genes": len(expression_out),
        },
        "gene_order_basis": GENE_ORDER_BASIS,
        "expression_label": EXPRESSION_LABEL,
        "genes": genes_out,
        "drugs": drugs_out,
        "expression": expression_out,
        "sources": sources_out,
        "map_links": [],
        "truncation": {"associated_targets_total": len(genes_out), "associated_targets_truncated": False},
    }
    _assert_strictly_open_core(payload, allowed, forbidden_lower)
    assert_no_quote_fields(payload)
    return payload


def build_open_core_view_from_raw_dir(
    raw_dir: Path,
    disease_id: str,
    *,
    expected_release: str | None = None,
    max_payload_bytes: int = MAX_DISEASE_PAYLOAD_BYTES,
) -> dict[str, Any]:
    """Verify checksums of a local raw Open Targets slice dir and transform to open_core view."""
    clean_id = validate_mondo_id(disease_id)
    if raw_dir.is_symlink() or not raw_dir.is_dir():
        raise UpstreamFetchError(f"invalid raw slice directory for {clean_id}")
    manifest_raw = _read_regular_file(raw_dir / "manifest.json", max_bytes=MAX_VIEW_FILE_BYTES).decode("utf-8")
    manifest = json.loads(manifest_raw, parse_constant=_reject_json_constant)
    if not isinstance(manifest, dict):
        raise UpstreamFetchError("raw manifest.json must be a JSON object")
    if manifest.get("disease_id") != clean_id:
        raise UpstreamFetchError("raw manifest disease_id mismatch")
    release = str(manifest.get("release") or "")
    if not RELEASE_RE.fullmatch(release):
        raise UpstreamFetchError(f"invalid release in raw manifest: {release!r}")
    if expected_release is not None and release != expected_release:
        raise UpstreamFetchError(f"raw release {release!r} != expected {expected_release!r}")

    requests = manifest.get("requests")
    sha_map = manifest.get("sha256")
    if not isinstance(requests, list) or not isinstance(sha_map, dict):
        raise UpstreamFetchError("raw manifest missing requests/sha256")

    by_kind: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = collections.defaultdict(list)
    seen_files: set[str] = set()
    for req in requests:
        if not isinstance(req, dict):
            raise UpstreamFetchError("raw manifest contains malformed request")
        fname = req.get("file")
        kind = req.get("kind")
        if not isinstance(fname, str) or not SAFE_FILENAME_RE.fullmatch(fname) or fname.startswith(".") or fname == "manifest.json":
            raise UpstreamFetchError(f"raw manifest names unsafe file {fname!r}")
        if fname in seen_files:
            raise UpstreamFetchError(f"duplicate file {fname!r} in raw manifest")
        seen_files.add(fname)
        digest = sha_map.get(fname)
        if not isinstance(digest, str) or not SHA256_HEX_RE.fullmatch(digest):
            raise UpstreamFetchError(f"missing/invalid sha256 for {fname!r}")
        raw_bytes = _read_regular_file(raw_dir / fname, max_bytes=MAX_UPSTREAM_RESPONSE_BYTES)
        if hashlib.sha256(raw_bytes).hexdigest() != digest:
            raise UpstreamFetchError(f"sha256 mismatch for {fname!r}")
        doc = json.loads(raw_bytes.decode("utf-8"), parse_constant=_reject_json_constant)
        if not isinstance(doc, dict) or not isinstance(doc.get("response"), dict):
            raise UpstreamFetchError(f"{fname} missing response object")
        by_kind[str(kind)].append((req, doc["response"]))

    for req_kind in ("meta", "associations", "drugs"):
        if not by_kind.get(req_kind):
            raise UpstreamFetchError(f"raw slice missing {req_kind}")

    meta_rel = _extract_release_from_meta(by_kind["meta"][0][1])
    if meta_rel != release:
        raise UpstreamFetchError(f"meta release {meta_rel!r} != manifest release {release!r}")

    expr_docs: dict[str, dict[str, Any]] = {}
    for req, resp in by_kind.get("expression", []):
        gene = (req.get("variables") or {}).get("gene")
        if isinstance(gene, str) and ENSEMBL_GENE_RE.fullmatch(gene):
            expr_docs[gene] = resp

    return build_open_core_view_from_graphql(
        clean_id,
        release=release,
        assoc_doc=by_kind["associations"][0][1],
        drugs_doc=by_kind["drugs"][0][1],
        expression_docs=expr_docs,
        view_origin="on_demand_local",
        reviewed=False,
        cached=False,
        origin_label=f"On-demand view from local Open Targets release {release}",
        max_payload_bytes=max_payload_bytes,
    )


# ---------------------------------------------------------------- Disk + SQLite LRU Byte-Cap Cache


class DiseaseViewCache:
    """Thread-safe `(disease_id, ot_release)` disk + SQLite LRU cache bounded by total bytes."""

    def __init__(self, cache_dir: str | Path, *, max_bytes: int = DEFAULT_OT_CACHE_MAX_BYTES) -> None:
        if isinstance(max_bytes, bool) or int(max_bytes) < 1024:
            raise ValueError("ot_cache_max_bytes must be >= 1024")
        raw_dir = Path(cache_dir)
        if raw_dir.is_symlink():
            raise ValueError(f"ot_cache_dir must not be a symlink: {raw_dir}")
        raw_dir.mkdir(parents=True, exist_ok=True)
        self.root = raw_dir.resolve(strict=True)
        self.entries_dir = self.root / "entries"
        if self.entries_dir.is_symlink():
            raise ValueError("cache entries/ must not be a symlink")
        self.entries_dir.mkdir(exist_ok=True)
        self.entries_root = self.entries_dir.resolve(strict=True)
        self.db_path = self.root / "disease_cache.sqlite"
        if self.db_path.is_symlink():
            raise ValueError("disease_cache.sqlite must not be a symlink")
        self.max_bytes = int(max_bytes)
        self._lock = threading.Lock()
        self._seq = 0
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS cache_entries (
                        disease_id TEXT NOT NULL,
                        ot_release TEXT NOT NULL,
                        rel_path TEXT NOT NULL,
                        size_bytes INTEGER NOT NULL,
                        sha256 TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        last_accessed_at REAL NOT NULL,
                        access_seq INTEGER NOT NULL,
                        PRIMARY KEY (disease_id, ot_release)
                    );
                    CREATE INDEX IF NOT EXISTS idx_cache_lru ON cache_entries(last_accessed_at, access_seq);
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def _entry_path(self, disease_id: str, ot_release: str) -> Path:
        clean_id = validate_mondo_id(disease_id)
        if not RELEASE_RE.fullmatch(ot_release):
            raise ValueError(f"invalid ot_release {ot_release!r}")
        rel_dir = self.entries_dir / ot_release
        if rel_dir.is_symlink():
            raise CacheCorruptionError("symlinked release directory in cache")
        rel_dir.mkdir(exist_ok=True)
        resolved_rel_dir = rel_dir.resolve(strict=True)
        if resolved_rel_dir.parent != self.entries_root:
            raise CacheCorruptionError("cache release directory escaped cache root")
        fpath = rel_dir / f"{clean_id}.json"
        if fpath.is_symlink():
            raise CacheCorruptionError("symlinked cache file refused")
        if fpath.resolve().parent != resolved_rel_dir:
            raise CacheCorruptionError("cache file escaped release directory")
        return fpath

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _safe_unlink_cache_entry(self, rel_path: str) -> None:
        if not rel_path or "\x00" in rel_path:
            return
        target = self.entries_dir / rel_path
        if target.is_symlink():
            return
        try:
            resolved = target.resolve(strict=True)
        except OSError:
            return
        if resolved == self.entries_root or not resolved.is_relative_to(self.entries_root):
            return
        if resolved.is_file():
            resolved.unlink(missing_ok=True)

    def get(self, disease_id: str, ot_release: str) -> dict[str, Any] | None:
        clean_id = validate_mondo_id(disease_id)
        if not RELEASE_RE.fullmatch(ot_release):
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT rel_path, size_bytes, sha256 FROM cache_entries WHERE disease_id = ? AND ot_release = ?",
                    (clean_id, ot_release),
                ).fetchone()
                if row is None:
                    return None
                rel_path = str(row["rel_path"])
                expected_sha = str(row["sha256"])
                expected_size = int(row["size_bytes"])
                target = self.entries_dir / rel_path
                try:
                    if target.is_symlink() or not target.is_file():
                        raise CacheCorruptionError("cached file missing or symlinked")
                    resolved_target = target.resolve(strict=True)
                    if not resolved_target.is_relative_to(self.entries_root):
                        raise CacheCorruptionError("cached file path escaped cache root")
                    raw = _read_regular_file(resolved_target, max_bytes=MAX_VIEW_FILE_BYTES)
                    if len(raw) != expected_size or hashlib.sha256(raw).hexdigest() != expected_sha:
                        raise CacheCorruptionError("cached file checksum or size mismatch")
                    doc = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
                    del raw
                    if not isinstance(doc, dict) or doc.get("disease_id") != clean_id or doc.get("ot_release") != ot_release:
                        raise CacheCorruptionError("cached payload identity mismatch")
                    _table, allowed, forbidden_lower = load_open_core_source_table()
                    _assert_strictly_open_core(doc, allowed, forbidden_lower)
                    assert_no_quote_fields(doc)
                except Exception as exc:
                    conn.execute(
                        "DELETE FROM cache_entries WHERE disease_id = ? AND ot_release = ?",
                        (clean_id, ot_release),
                    )
                    conn.commit()
                    self._safe_unlink_cache_entry(rel_path)
                    raise CacheCorruptionError(f"corrupt cached entry for {clean_id}/{ot_release}: {exc}") from exc

                now = time.time()
                conn.execute(
                    "UPDATE cache_entries SET last_accessed_at = ?, access_seq = ? WHERE disease_id = ? AND ot_release = ?",
                    (now, self._next_seq(), clean_id, ot_release),
                )
                conn.commit()
                out = dict(doc)
                out["cached"] = True
                out["reviewed"] = False
                out["view_origin"] = "on_demand_cached"
                out["origin_label"] = f"On-demand cached view (Open Targets {ot_release})"
                return out
            finally:
                conn.close()

    def latest_for_disease(self, disease_id: str) -> dict[str, Any] | None:
        clean_id = validate_mondo_id(disease_id)
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT ot_release FROM cache_entries WHERE disease_id = ? ORDER BY ot_release DESC, last_accessed_at DESC",
                    (clean_id,),
                ).fetchall()
            finally:
                conn.close()
        for row in rows:
            res = self.get(clean_id, str(row["ot_release"]))
            if res is not None:
                return res
        return None

    def put(
        self,
        disease_id: str,
        ot_release: str,
        payload: dict[str, Any],
        *,
        max_entry_bytes: int | None = MAX_VIEW_FILE_BYTES,
    ) -> bool:
        """Atomically cache payload and enforce `max_bytes` via LRU eviction. Returns True if cached."""
        clean_id = validate_mondo_id(disease_id)
        if not RELEASE_RE.fullmatch(ot_release):
            raise ValueError(f"invalid ot_release {ot_release!r}")

        to_store = {
            **payload,
            "disease_id": clean_id,
            "ot_release": ot_release,
            "reviewed": False,
            "map_links": [],
        }
        to_store["stats"] = {**dict(payload.get("stats") or {}), "claims_from_papers": 0, "map_links": 0}
        raw_bytes = (json.dumps(to_store, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
        size_bytes = len(raw_bytes)
        if max_entry_bytes is not None and size_bytes > max_entry_bytes:
            raise UpstreamFetchError("disease payload exceeds maximum allowed size")
        if size_bytes > self.max_bytes:
            return False

        sha_hex = hashlib.sha256(raw_bytes).hexdigest()
        now = time.time()
        with self._lock:
            dest = self._entry_path(clean_id, ot_release)
            fd, tmp_str = tempfile.mkstemp(dir=dest.parent, prefix=f".{clean_id}.", suffix=".tmp")
            tmp_path = Path(tmp_str)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(raw_bytes)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(tmp_path, 0o644)
                os.replace(tmp_path, dest)
            finally:
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)

            rel_path = f"{ot_release}/{clean_id}.json"
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO cache_entries
                        (disease_id, ot_release, rel_path, size_bytes, sha256, created_at, last_accessed_at, access_seq)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(disease_id, ot_release) DO UPDATE SET
                        rel_path = excluded.rel_path,
                        size_bytes = excluded.size_bytes,
                        sha256 = excluded.sha256,
                        last_accessed_at = excluded.last_accessed_at,
                        access_seq = excluded.access_seq
                    """,
                    (clean_id, ot_release, rel_path, size_bytes, sha_hex, now, now, self._next_seq()),
                )

                total_bytes = int(conn.execute("SELECT COALESCE(SUM(size_bytes), 0) FROM cache_entries").fetchone()[0])
                if total_bytes > self.max_bytes:
                    victims = conn.execute(
                        """
                        SELECT disease_id, ot_release, rel_path, size_bytes
                        FROM cache_entries
                        WHERE NOT (disease_id = ? AND ot_release = ?)
                        ORDER BY last_accessed_at ASC, access_seq ASC, created_at ASC
                        """,
                        (clean_id, ot_release),
                    ).fetchall()
                    for vic in victims:
                        if total_bytes <= self.max_bytes:
                            break
                        self._safe_unlink_cache_entry(str(vic["rel_path"]))
                        conn.execute(
                            "DELETE FROM cache_entries WHERE disease_id = ? AND ot_release = ?",
                            (str(vic["disease_id"]), str(vic["ot_release"])),
                        )
                        total_bytes -= int(vic["size_bytes"])
                conn.commit()
            finally:
                conn.close()
        return True

    def stats(self) -> dict[str, int]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT COUNT(*) AS n_entries, COALESCE(SUM(size_bytes), 0) AS total_bytes FROM cache_entries"
                ).fetchone()
                return {
                    "entries": int(row["n_entries"]),
                    "total_bytes": int(row["total_bytes"]),
                    "max_bytes": self.max_bytes,
                }
            finally:
                conn.close()


# ---------------------------------------------------------------- Service Orchestrator


class DiseaseViewService:
    """Resolve `/api/disease?id=<MONDO_ID>` across reviewed stored views, cache, local mirror, and OT API."""

    def __init__(
        self,
        *,
        site_dir: Path,
        db_path: Path,
        cache_dir: Path,
        cache_max_bytes: int = DEFAULT_OT_CACHE_MAX_BYTES,
        ot_api_url: str | None = DEFAULT_OT_API_URL,
        ot_local_dir: str | Path | None = None,
        ot_release: str | None = None,
        ot_fetcher: UpstreamFetcher | None = None,
        request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
        total_fetch_timeout_seconds: float = DEFAULT_TOTAL_FETCH_TIMEOUT_SECONDS,
        query_timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
        progress_steps: int = PROGRESS_HANDLER_STEPS,
        rate_limit_requests: int = DEFAULT_RATE_LIMIT_REQUESTS,
        rate_limit_window_seconds: float = DEFAULT_RATE_LIMIT_WINDOW_SECONDS,
        upstream_rate_limit_requests: int = DEFAULT_UPSTREAM_RATE_LIMIT_REQUESTS,
        upstream_rate_limit_window_seconds: float = DEFAULT_UPSTREAM_RATE_LIMIT_WINDOW_SECONDS,
        meta_release_ttl_seconds: float = DEFAULT_META_RELEASE_TTL_SECONDS,
        max_concurrent_fetches: int = DEFAULT_MAX_CONCURRENT_FETCHES,
        max_request_total_bytes: int = MAX_REQUEST_TOTAL_BYTES,
        trust_proxy_headers: bool = False,
        allow_insecure_local_for_tests: bool = False,
        expression_genes: int = DEFAULT_EXPRESSION_GENES,
    ) -> None:
        self.site_dir = site_dir.resolve(strict=True)
        self.db_path = db_path.resolve(strict=True)
        self._has_map_tables = has_full_map_tables(self.db_path)
        self.query_timeout_seconds = float(query_timeout_seconds)
        self.progress_steps = int(progress_steps)
        self.request_timeout_seconds = float(request_timeout_seconds)
        self.total_fetch_timeout_seconds = float(total_fetch_timeout_seconds)
        self.meta_release_ttl_seconds = max(0.0, float(meta_release_ttl_seconds))
        if int(max_concurrent_fetches) < 1:
            raise ValueError("max_concurrent_fetches must be >= 1")
        self._fetch_semaphore = threading.BoundedSemaphore(int(max_concurrent_fetches))
        self._render_semaphore = threading.BoundedSemaphore(int(max_concurrent_fetches))
        if int(max_request_total_bytes) < 1024:
            raise ValueError("max_request_total_bytes must be >= 1024")
        self.max_request_total_bytes = int(max_request_total_bytes)
        self.expression_genes = max(0, min(25, int(expression_genes)))
        self.trust_proxy_headers = bool(trust_proxy_headers)

        if ot_release is not None and not RELEASE_RE.fullmatch(ot_release):
            raise ValueError(f"invalid ot_release {ot_release!r}")
        self.pinned_release = ot_release

        self._meta_lock = threading.Lock()
        self._cached_meta_release: tuple[str, float] | None = None

        self.cache = DiseaseViewCache(cache_dir, max_bytes=cache_max_bytes)
        self.ip_limiter = IpRateLimiter(
            max_requests=rate_limit_requests,
            window_seconds=rate_limit_window_seconds,
        )
        self.upstream_limiter = IpRateLimiter(
            max_requests=upstream_rate_limit_requests,
            window_seconds=upstream_rate_limit_window_seconds,
        )

        self.local_dir: Path | None = None
        if ot_local_dir is not None and str(ot_local_dir).strip():
            ld = Path(ot_local_dir)
            if ld.is_symlink() or not ld.is_dir():
                raise ValueError(f"ot_local_dir missing or symlinked: {ld}")
            self.local_dir = ld.resolve(strict=True)

        self.fetcher: UpstreamFetcher | None = None
        if ot_fetcher is not None:
            self.fetcher = ot_fetcher
        elif ot_api_url is not None and str(ot_api_url).strip().lower() not in {"", "off", "none", "disabled"}:
            self.fetcher = make_http_ot_fetcher(
                str(ot_api_url),
                allow_insecure_local_for_tests=allow_insecure_local_for_tests,
            )

        # Validate licence table eagerly on startup so misconfiguration fails fast.
        load_open_core_source_table()

    def _load_reviewed_stored_view(self, disease_id: str) -> dict[str, Any] | None:
        views_base = self.site_dir / "disease" / "views"
        if views_base.is_symlink() or not views_base.is_dir():
            return None
        resolved_base = views_base.resolve(strict=True)
        if not resolved_base.is_relative_to(self.site_dir):
            raise ValueError("reviewed disease views dir escapes site_dir")
        fpath = views_base / f"{disease_id}.json"
        if fpath.is_symlink():
            raise ValueError(f"symlinked reviewed disease view refused: {fpath.name}")
        if not fpath.exists():
            return None
        resolved_file = fpath.resolve(strict=True)
        if resolved_file.parent != resolved_base:
            raise ValueError("reviewed disease view path escapes views directory")
        raw = _read_regular_file(resolved_file, max_bytes=MAX_VIEW_FILE_BYTES)
        doc = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        if not isinstance(doc, dict) or doc.get("disease_id") != disease_id:
            raise ValueError(f"reviewed disease view {fpath.name} has invalid disease_id")
        _table, allowed, forbidden_lower = load_open_core_source_table()
        _assert_strictly_open_core(doc, allowed, forbidden_lower, allow_project_source=True)
        assert_no_quote_fields(doc)
        out = dict(doc)
        out["view_origin"] = "reviewed_stored"
        out["reviewed"] = True
        out["cached"] = False
        out.setdefault("origin_label", "Reviewed, checksummed stored view")
        return out

    def _find_local_disease_dir(self, disease_id: str) -> tuple[str, Path] | None:
        if self.local_dir is None:
            return None
        candidates: list[Path] = []
        if self.pinned_release is not None:
            rel_path = self.local_dir / self.pinned_release
            if rel_path.is_symlink():
                raise UpstreamFetchError("local release dir is a symlink")
            if rel_path.is_dir():
                rel_res = _safe_child_dir(self.local_dir, self.pinned_release, root_resolved=self.local_dir)
                if (rel_res / disease_id).exists():
                    candidates.append(_safe_child_dir(rel_res, disease_id, root_resolved=self.local_dir))
        else:
            if (self.local_dir / disease_id).exists():
                candidates.append(_safe_child_dir(self.local_dir, disease_id, root_resolved=self.local_dir))
            release_dirs = [
                p for p in self.local_dir.iterdir()
                if RELEASE_RE.fullmatch(p.name)
            ]
            for p in sorted(release_dirs, key=lambda x: x.name, reverse=True):
                if p.is_symlink() or not p.is_dir():
                    raise UpstreamFetchError("local release entry is invalid")
                rel_res = _safe_child_dir(self.local_dir, p.name, root_resolved=self.local_dir)
                if (rel_res / disease_id).exists():
                    candidates.append(_safe_child_dir(rel_res, disease_id, root_resolved=self.local_dir))
                    break

        for ddir in candidates:
            raw_sub = ddir / "raw"
            if raw_sub.is_symlink():
                raise UpstreamFetchError("local raw/ subdir is a symlink")
            if raw_sub.is_dir() and (raw_sub / "manifest.json").exists():
                return "raw", raw_sub.resolve(strict=True)
            mpath = ddir / "manifest.json"
            if mpath.is_symlink():
                raise UpstreamFetchError("local manifest.json is a symlink")
            if mpath.is_file():
                m_doc = json.loads(
                    _read_regular_file(mpath, max_bytes=MAX_VIEW_FILE_BYTES).decode("utf-8"),
                    parse_constant=_reject_json_constant,
                )
                if isinstance(m_doc, dict) and m_doc.get("format") == "open_core_views_v1":
                    return "views", ddir
                return "raw", ddir
        return None

    def _get_cached_meta_release(self) -> str | None:
        if self.meta_release_ttl_seconds <= 0:
            return None
        now = time.monotonic()
        with self._meta_lock:
            if self._cached_meta_release is not None:
                rel, expires_at = self._cached_meta_release
                if now < expires_at:
                    return rel
                self._cached_meta_release = None
        return None

    def _set_cached_meta_release(self, release: str) -> None:
        if self.meta_release_ttl_seconds <= 0:
            return
        expires_at = time.monotonic() + self.meta_release_ttl_seconds
        with self._meta_lock:
            self._cached_meta_release = (release, expires_at)

    def _fetch_from_upstream(self, disease_id: str, release: str, deadline: float) -> dict[str, Any]:
        if self.fetcher is None:
            raise UpstreamFetchError("Open Targets API fetcher is disabled")

        clean_id = validate_mondo_id(disease_id)
        table, allowed, forbidden_lower = load_open_core_source_table()
        built_budget = _BuiltPayloadBudget(MAX_DISEASE_PAYLOAD_BYTES)

        def _rem() -> float:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise UpstreamTimeoutError("Open Targets fetch exceeded total time budget")
            return min(self.request_timeout_seconds, rem)

        assoc_doc = self.fetcher(Q_ASSOCIATIONS, {"id": clean_id, "index": 0, "size": DEFAULT_MAX_ROWS}, _rem())
        try:
            (
                disease_name,
                assoc_total_count,
                assoc_rows_count,
                genes_out,
                used_sources,
                top_expr_gene_ids,
            ) = _extract_associations_open_core(
                clean_id,
                release=release,
                assoc_doc=assoc_doc,
                table=table,
                allowed=allowed,
                forbidden_lower=forbidden_lower,
                top_expression_genes=self.expression_genes,
                built_budget=built_budget,
                deadline=deadline,
            )
        finally:
            del assoc_doc

        drugs_doc = self.fetcher(Q_DRUGS, {"id": clean_id}, _rem())
        try:
            drugs_out, drug_sources = _extract_drugs_open_core(
                clean_id,
                drugs_doc=drugs_doc,
                table=table,
                allowed=allowed,
                forbidden_lower=forbidden_lower,
                built_budget=built_budget,
                deadline=deadline,
            )
            used_sources |= drug_sources
        finally:
            del drugs_doc

        expression_out: list[dict[str, Any]] = []
        if top_expr_gene_ids:
            gene_rank_lookup = {g["gene_id"]: g["rank"] for g in genes_out}
            for gid in sorted(top_expr_gene_ids, key=lambda g: gene_rank_lookup[g]):
                edoc = self.fetcher(
                    Q_EXPRESSION,
                    {"gene": gid, "index": 0, "size": DEFAULT_MAX_ROWS},
                    _rem(),
                )
                try:
                    expr_entry, expr_sources = _extract_single_expression_open_core(
                        gid,
                        edoc=edoc,
                        table=table,
                        allowed=allowed,
                        forbidden_lower=forbidden_lower,
                        built_budget=built_budget,
                        deadline=deadline,
                    )
                    used_sources |= expr_sources
                    if expr_entry is not None:
                        expression_out.append(expr_entry)
                finally:
                    del edoc

        _check_deadline(deadline)
        return _assemble_open_core_payload(
            clean_id,
            release=release,
            disease_name=disease_name,
            assoc_total_count=assoc_total_count,
            assoc_rows_count=assoc_rows_count,
            genes_out=genes_out,
            drugs_out=drugs_out,
            expression_out=expression_out,
            used_sources=used_sources,
            table=table,
            allowed=allowed,
            forbidden_lower=forbidden_lower,
            view_origin="on_demand_live",
            reviewed=False,
            cached=False,
            origin_label=f"On-demand live view (Open Targets {release})",
            deadline=deadline,
        )

    def _attach_map_links(
        self,
        payload: dict[str, Any],
        disease_curie: str,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        if not self._has_map_tables:
            return payload
        _check_deadline(deadline)
        q_timeout = self.query_timeout_seconds
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise UpstreamTimeoutError("Open Targets fetch exceeded total time budget")
            q_timeout = min(q_timeout, rem)
        res = query_node_links(
            self.db_path,
            node=f"disease:{disease_curie}",
            page=1,
            timeout_seconds=q_timeout,
            progress_steps=self.progress_steps,
        )
        assert_no_quote_fields(res)
        links = list(res.get("links") or [])
        total = int(res.get("total") or 0)
        out = dict(payload)
        out["map_links"] = links
        out["stats"] = {
            **dict(payload.get("stats") or {}),
            "map_links": total,
            "claims_from_papers": sum(int(lk.get("nc") or 0) for lk in links) if links else int((payload.get("stats") or {}).get("claims_from_papers") or 0),
        }
        return out

    @contextlib.contextmanager
    def _render_slot(self, timeout_s: float | None = None) -> Iterator[None]:
        wait_s = max(0.05, float(self.request_timeout_seconds if timeout_s is None else timeout_s))
        if not self._render_semaphore.acquire(timeout=wait_s):
            raise UpstreamBusyError("disease view render slots full; try again shortly", retry_after=5)
        try:
            yield
        finally:
            self._render_semaphore.release()

    def _finish_view(
        self,
        payload: dict[str, Any],
        curie: str,
        *,
        as_json: bool,
        deadline: float | None = None,
    ) -> dict[str, Any] | bytes:
        _check_deadline(deadline)
        out = self._attach_map_links(payload, curie, deadline=deadline)
        _check_deadline(deadline)
        if as_json:
            return _serialize_disease_json(out)
        assert_no_quote_fields(out)
        return out

    def get_disease_view(self, raw_disease_id: str | None, *, client_ip: str) -> dict[str, Any]:
        result = self._get_disease_view_core(raw_disease_id, client_ip=client_ip, as_json=False)
        assert isinstance(result, dict)
        return result

    def get_disease_view_json(self, raw_disease_id: str | None, *, client_ip: str) -> bytes:
        result = self._get_disease_view_core(raw_disease_id, client_ip=client_ip, as_json=True)
        assert isinstance(result, bytes)
        return result

    def _get_disease_view_core(
        self,
        raw_disease_id: str | None,
        *,
        client_ip: str,
        as_json: bool,
    ) -> dict[str, Any] | bytes:
        clean_id = validate_mondo_id(raw_disease_id)
        self.ip_limiter.check_and_record(client_ip)

        # 1. Preferred: reviewed, checksummed stored view in bundle site/
        if as_json:
            with self._render_slot():
                stored = self._load_reviewed_stored_view(clean_id)
                if stored is not None:
                    return _serialize_disease_json(stored)
        else:
            stored = self._load_reviewed_stored_view(clean_id)
            if stored is not None:
                assert_no_quote_fields(stored)
                return stored

        curie = mondo_to_curie(clean_id)

        # 2. Local copy/mirror if configured
        local_hit = self._find_local_disease_dir(clean_id)
        if local_hit is not None:
            def _load_local() -> dict[str, Any] | bytes:
                kind, path = local_hit
                if kind == "views":
                    payload = build_open_core_view_from_views_dir(
                        path,
                        clean_id,
                        view_origin="on_demand_local",
                        reviewed=False,
                        cached=False,
                    )
                    payload["origin_label"] = f"On-demand view from local Open Targets release {payload['ot_release']}"
                else:
                    payload = build_open_core_view_from_raw_dir(
                        path,
                        clean_id,
                        expected_release=self.pinned_release,
                        max_payload_bytes=MAX_VIEW_FILE_BYTES,
                    )
                if self.pinned_release is not None and payload["ot_release"] != self.pinned_release:
                    raise UpstreamFetchError(
                        f"local release {payload['ot_release']!r} != configured {self.pinned_release!r}"
                    )
                self.cache.put(clean_id, payload["ot_release"], payload, max_entry_bytes=MAX_VIEW_FILE_BYTES)
                return self._finish_view(payload, curie, as_json=as_json)

            if as_json:
                with self._render_slot():
                    return _load_local()
            return _load_local()

        # 3. Pinned release cache lookup
        if self.pinned_release is not None:
            def _pinned_cache_hit() -> dict[str, Any] | bytes | None:
                try:
                    cached_doc = self.cache.get(clean_id, self.pinned_release)
                except CacheCorruptionError:
                    if self.fetcher is None:
                        raise
                    cached_doc = None
                if cached_doc is not None:
                    return self._finish_view(cached_doc, curie, as_json=as_json)
                return None

            if as_json:
                with self._render_slot():
                    rendered = _pinned_cache_hit()
            else:
                rendered = _pinned_cache_hit()
            if rendered is not None:
                return rendered

        # 4. Upstream Open Targets API (when enabled)
        if self.fetcher is None:
            if self.pinned_release is None:
                if as_json:
                    with self._render_slot():
                        fallback_cached = self.cache.latest_for_disease(clean_id)
                        if fallback_cached is not None:
                            return self._finish_view(fallback_cached, curie, as_json=True)
                else:
                    fallback_cached = self.cache.latest_for_disease(clean_id)
                    if fallback_cached is not None:
                        return self._finish_view(fallback_cached, curie, as_json=False)
            raise DiseaseNotFoundError(f"disease {clean_id} not available in local Open Targets release")

        deadline = time.monotonic() + self.total_fetch_timeout_seconds
        budget = _RequestByteBudget(self.max_request_total_bytes)
        token = _REQUEST_BYTE_BUDGET.set(budget)
        sem_acquired = False
        global_charged = False
        try:
            target_release = self.pinned_release
            if target_release is None:
                target_release = self._get_cached_meta_release()

            if target_release is None:
                try:
                    if not self._fetch_semaphore.acquire(blocking=False):
                        raise UpstreamBusyError("upstream Open Targets fetch slots full; try again shortly", retry_after=5)
                    sem_acquired = True
                    self.upstream_limiter.check_and_record("global")
                    global_charged = True
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise UpstreamTimeoutError("Open Targets fetch exceeded total time budget")
                    meta_doc = self.fetcher(Q_META, {}, min(self.request_timeout_seconds, rem))
                    target_release = _extract_release_from_meta(meta_doc)
                    del meta_doc
                    self._set_cached_meta_release(target_release)
                except (UpstreamBusyError, UpstreamFetchError, UpstreamTimeoutError, RateLimitExceededError):
                    if as_json and not sem_acquired:
                        with self._render_slot():
                            try:
                                cached_fallback = self.cache.latest_for_disease(clean_id)
                            except CacheCorruptionError:
                                cached_fallback = None
                            if cached_fallback is not None:
                                return self._finish_view(cached_fallback, curie, as_json=True)
                    else:
                        try:
                            cached_fallback = self.cache.latest_for_disease(clean_id)
                        except CacheCorruptionError:
                            cached_fallback = None
                        if cached_fallback is not None:
                            return self._finish_view(cached_fallback, curie, as_json=as_json)
                    raise

            def _cache_hit_for_release() -> dict[str, Any] | bytes | None:
                try:
                    cached_doc = self.cache.get(clean_id, target_release)
                except CacheCorruptionError:
                    cached_doc = None
                if cached_doc is not None:
                    return self._finish_view(cached_doc, curie, as_json=as_json)
                return None

            if as_json and not sem_acquired:
                with self._render_slot():
                    rendered = _cache_hit_for_release()
            else:
                rendered = _cache_hit_for_release()
            if rendered is not None:
                return rendered

            if not sem_acquired:
                if not self._fetch_semaphore.acquire(blocking=False):
                    raise UpstreamBusyError("upstream Open Targets fetch slots full; try again shortly", retry_after=5)
                sem_acquired = True

            if not global_charged:
                self.upstream_limiter.check_and_record("global")
            payload = self._fetch_from_upstream(clean_id, target_release, deadline)
            _check_deadline(deadline)
            self.cache.put(clean_id, target_release, payload, max_entry_bytes=MAX_DISEASE_PAYLOAD_BYTES)
            _check_deadline(deadline)
            return self._finish_view(payload, curie, as_json=as_json, deadline=deadline)
        finally:
            if sem_acquired:
                self._fetch_semaphore.release()
            _REQUEST_BYTE_BUDGET.reset(token)
