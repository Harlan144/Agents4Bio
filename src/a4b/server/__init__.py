"""Lab Server (Phase 0 + Phase 1): FastAPI + uvicorn serving `site/`, `/health`, and read-only `/api/*`."""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any
import urllib.parse
import weakref

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send
import uvicorn

from a4b._sqlite import sqlite3
from a4b.feeds import (
    ATOM_CONTENT_TYPE,
    CACHE_CONTROL_PUBLIC,
    FeedNotFoundError,
    FeedTimeoutError,
    InvalidFeedIdError,
    build_all_feed_xml_from_sqlite,
    build_disease_feed_xml,
    build_entity_feed_xml,
    build_paper_feed_xml,
    compute_feed_etag,
    disease_feed_exists,
    entity_feed_exists,
    etag_matches,
    paper_feed_exists,
    validate_entity_curie,
    validate_mondo_id,
    validate_pmcid,
)
from a4b.server.diseases import (
    DEFAULT_OT_API_URL,
    DEFAULT_OT_CACHE_MAX_BYTES,
    DEFAULT_RATE_LIMIT_REQUESTS,
    DEFAULT_RATE_LIMIT_WINDOW_SECONDS,
    DEFAULT_REQUEST_TIMEOUT_SECONDS,
    DEFAULT_TOTAL_FETCH_TIMEOUT_SECONDS,
    DEFAULT_UPSTREAM_RATE_LIMIT_REQUESTS,
    DEFAULT_UPSTREAM_RATE_LIMIT_WINDOW_SECONDS,
    CacheCorruptionError,
    DiseaseNotFoundError,
    DiseaseViewService,
    RateLimitExceededError,
    UpstreamBusyError,
    UpstreamFetchError,
    UpstreamFetcher,
    UpstreamTimeoutError,
    extract_client_ip,
    validate_mondo_id as validate_disease_id,
)
from a4b.server.fts import (
    API_VERSION,
    FTS_DB_FILENAME,
    PROGRESS_HANDLER_STEPS,
    QUERY_TIMEOUT_SECONDS,
    InvalidQueryError,
    QueryTimeoutError,
    assert_no_quote_fields,
    build_fts_index,
    has_full_map_tables,
    open_ro_immutable,
    query_bundle_members,
    query_fts_search,
    query_node_links,
    query_unresolved_candidates,
    run_with_progress_timeout,
    validate_fts_db,
    validate_map_sqlite_no_quotes,
)
from a4b.server.entity_disease_api import (
    DatabaseUnavailableError,
    get_disease,
    get_node,
    list_diseases,
    validate_disease_sort,
)
from a4b.server.paper_api import (
    DEFAULT_LIMIT as PAPER_API_DEFAULT_LIMIT,
    get_contributor,
    get_paper,
    list_papers,
    validate_substring_query,
)
from a4b.server.shell_pages import (
    HANDLE_RE,
    PAPER_ID_RE,
    render_dynamic_contributor_html,
    render_dynamic_paper_html,
)
from a4b.server.tiles_api import (
    TILES_DB_FILENAME,
    TilesDatabaseNotFoundError,
    TilesPolicyError,
    get_tile,
    get_tiles_meta,
)

_LOGGER = logging.getLogger(__name__)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant {token!r}")


def read_health_payload(
    db_path: Path,
    *,
    check_evidence_summary: bool = True,
    timeout_seconds: float | None = None,
    progress_steps: int = PROGRESS_HANDLER_STEPS,
) -> dict[str, Any]:
    """Read SQLite metadata and counts from `a4b_map.sqlite` in immutable read-only mode."""
    conn = open_ro_immutable(db_path)
    try:
        def _read() -> dict[str, Any]:
            rows = conn.execute("SELECT * FROM meta").fetchall()
            if len(rows) != 1:
                raise ValueError(f"expected 1 row in meta table, got {len(rows)}")
            row = rows[0]
            validate_map_sqlite_no_quotes(conn, check_evidence_summary=check_evidence_summary)
            keys = set(row.keys())
            return {
                "status": "ok",
                "build_commit": str(row["build_commit"]),
                "built_at": str(row["built_at"]),
                "counts": {
                    "papers": int(row["paper_count"]),
                    "claims": int(row["claim_count"]),
                    "nodes": int(row["node_count"]),
                    "links": int(row["link_count"]),
                    "edges": int(row["edge_count"]) if "edge_count" in keys else 0,
                    "single_claim_links": int(row["single_claim_link_count"]) if "single_claim_link_count" in keys else 0,
                    "method_performance_claims": (
                        int(row["method_performance_claim_count"]) if "method_performance_claim_count" in keys else 0
                    ),
                    "open_targets_rows": int(row["open_targets_row_count"]) if "open_targets_row_count" in keys else 0,
                },
            }

        if timeout_seconds is not None:
            return run_with_progress_timeout(conn, _read, timeout_seconds=timeout_seconds, steps=progress_steps)
        return _read()
    finally:
        conn.close()


_DEPLOY_ERROR_OK_RESULTS: frozenset[str] = frozenset({"ok", "deployed", "noop"})
_ABS_POSIX_PATH_RE = re.compile(r"/(?:home|var|tmp|etc|opt|usr|root|n|srv|Users)/[^\s'\",;)\]]+")
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s'\",;)\]]+")
_TILDE_PATH_RE = re.compile(r"~[A-Za-z0-9._-]*/[^\s'\",;)\]]+")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_USER_HOST_RE = re.compile(r"\b[A-Za-z0-9._-]+@[A-Za-z0-9.-]+\b")


def _sanitize_deploy_error(detail: str, *, max_len: int = 240) -> str:
    """Collapse whitespace, strip local paths/IPs/user@host tokens, and cap length."""
    text = " ".join(detail.split())
    text = _WIN_PATH_RE.sub("<path>", text)
    text = _ABS_POSIX_PATH_RE.sub("<path>", text)
    text = _TILDE_PATH_RE.sub("<path>", text)
    text = _USER_HOST_RE.sub("<user>", text)
    text = _IPV4_RE.sub("<ip>", text)
    if len(text) > max_len:
        return text[: max_len - 3].rstrip() + "..."
    return text


def read_deploy_status(status_file: Path | None) -> dict[str, str | None]:
    """Read deploy status fields from `status.json`.

    Missing status file returns `None` fields for local development; present but
    corrupt or symlinked status files fail loudly.
    """
    if status_file is None:
        return {"deployed_at": None, "last_deploy_result": None, "last_deploy_at": None}
    if status_file.is_symlink():
        raise ValueError(f"status file must not be a symlink: {status_file}")
    if not status_file.exists():
        return {"deployed_at": None, "last_deploy_result": None, "last_deploy_at": None}
    if not status_file.is_file():
        raise ValueError(f"status path is not a regular file: {status_file}")

    raw = status_file.read_text(encoding="utf-8")
    doc = json.loads(raw, parse_constant=_reject_json_constant)
    if not isinstance(doc, dict):
        raise ValueError("status.json must be a JSON object")

    result: dict[str, str | None] = {}
    for field in ("deployed_at", "last_deploy_result", "last_deploy_at"):
        val = doc.get(field)
        if val is not None and not isinstance(val, str):
            raise ValueError(f"status.json field {field!r} must be a string or null")
        result[field] = val
    last_result = result.get("last_deploy_result")
    if last_result is not None and last_result not in _DEPLOY_ERROR_OK_RESULTS:
        detail = doc.get("detail")
        if detail is not None and not isinstance(detail, str):
            raise ValueError("status.json field 'detail' must be a string or null")
        if isinstance(detail, str) and detail.strip():
            result["last_deploy_error"] = _sanitize_deploy_error(detail)
    return result


def validate_bundle_dir(bundle_dir: str | Path) -> tuple[Path, Path]:
    """Validate `<bundle>/site/` and `<bundle>/map/a4b_map.sqlite` and return resolved paths."""
    bundle = Path(bundle_dir)
    if not bundle.exists() or not bundle.is_dir():
        raise FileNotFoundError(f"bundle directory not found: {bundle}")

    site_dir = bundle / "site"
    map_dir = bundle / "map"
    if site_dir.is_symlink() or not site_dir.is_dir():
        raise ValueError(f"bundle missing site/ directory (or is symlink): {site_dir}")
    if map_dir.is_symlink() or not map_dir.is_dir():
        raise ValueError(f"bundle missing map/ directory (or is symlink): {map_dir}")

    index_path = site_dir / "index.html"
    if index_path.is_symlink() or not index_path.is_file() or index_path.stat().st_size <= 0:
        raise ValueError(f"bundle missing non-empty regular site/index.html: {index_path}")

    db_path = map_dir / "a4b_map.sqlite"
    if db_path.is_symlink() or not db_path.is_file():
        raise ValueError(f"bundle missing regular map/a4b_map.sqlite: {db_path}")

    read_health_payload(db_path)
    return site_dir.resolve(strict=True), db_path.resolve(strict=True)


def _canonical_redirect_location(raw_location: str) -> str:
    """Normalize a same-origin redirect location to a single leading slash."""
    parsed = urllib.parse.urlsplit(raw_location)
    path_part = parsed.path or "/"
    parts = [p for p in urllib.parse.unquote(path_part).split("/") if p]
    canonical_path = "/" + "/".join(urllib.parse.quote(p, safe="") for p in parts)
    if path_part.endswith("/") and canonical_path != "/":
        canonical_path += "/"
    if parsed.query:
        return f"{canonical_path}?{parsed.query}"
    return canonical_path


class _PathAndMethodGuardMiddleware:
    """ASGI middleware enforcing method, path, trailing-slash, and header hygiene."""

    def __init__(self, app: ASGIApp, *, site_dir: Path, enable_submit: bool = False) -> None:
        self.app = app
        self.site_dir = site_dir
        self.enable_submit = enable_submit

    async def _send_json(
        self,
        send: Send,
        *,
        status: int,
        payload: dict[str, Any],
        head_only: bool = False,
        extra_headers: list[tuple[bytes, bytes]] | None = None,
    ) -> None:
        body = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
        headers: list[tuple[bytes, bytes]] = [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"cache-control", b"no-store"),
            (b"x-content-type-options", b"nosniff"),
        ]
        if extra_headers:
            headers.extend(extra_headers)
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": b"" if head_only else body})

    def _inspect_path(self, scope: Scope) -> tuple[str, str | None]:
        """Validate ASGI `raw_path` and `path`. Returns `(status_tag, redirect_location)`."""
        raw_bytes = scope.get("raw_path")
        raw_target = raw_bytes.decode("latin-1") if isinstance(raw_bytes, (bytes, bytearray)) else ""
        path_str = str(scope.get("path") or "")

        for candidate in (raw_target, path_str):
            if not candidate:
                continue
            parsed = urllib.parse.urlsplit(candidate)
            if (
                parsed.scheme
                or parsed.netloc
                or candidate.startswith("//")
                or parsed.path.startswith("//")
                or "//" in parsed.path
            ):
                return "bad_request", None
            if "\x00" in candidate or "\\" in candidate:
                return "bad_request", None
            unquoted = urllib.parse.unquote(parsed.path)
            if (
                "\x00" in unquoted
                or "\\" in unquoted
                or not unquoted.startswith("/")
                or unquoted.startswith("//")
                or "//" in unquoted
            ):
                return "bad_request", None
            if any(p in {".", ".."} for p in unquoted.split("/")):
                return "forbidden", None

        if not path_str.startswith("/"):
            return "bad_request", None

        raw_parts = [p for p in path_str.split("/") if p]
        if any(p in {".", ".."} for p in raw_parts):
            return "forbidden", None

        cur = self.site_dir
        for part in raw_parts:
            cur = cur / part
            if cur.is_symlink():
                return "forbidden", None
            try:
                resolved_cur = cur.resolve(strict=True)
            except OSError:
                if (
                    len(raw_parts) == 2
                    and raw_parts[0] in {"papers", "contributors"}
                    and not path_str.endswith("/")
                ):
                    slug = raw_parts[1]
                    pattern = PAPER_ID_RE if raw_parts[0] == "papers" else HANDLE_RE
                    if pattern.fullmatch(slug):
                        canonical = f"/{raw_parts[0]}/{urllib.parse.quote(slug, safe='')}/"
                        qs_bytes = scope.get("query_string") or b""
                        if isinstance(qs_bytes, (bytes, bytearray)) and qs_bytes:
                            qs_str = bytes(qs_bytes).decode("latin-1")
                            if not qs_str.isascii() or "\r" in qs_str or "\n" in qs_str or "\x00" in qs_str:
                                return "bad_request", None
                            canonical = f"{canonical}?{qs_str}"
                        return "redirect", canonical
                return "pass", None
            if resolved_cur == self.site_dir or not resolved_cur.is_relative_to(self.site_dir):
                return "forbidden", None

        if raw_parts and path_str != "/health":
            if cur.is_file() and path_str.endswith("/"):
                return "not_found", None
            if cur.is_dir() and not path_str.endswith("/"):
                idx = cur / "index.html"
                if idx.is_symlink() or not idx.is_file():
                    return "not_found", None
                canonical = "/" + "/".join(urllib.parse.quote(p, safe="") for p in raw_parts) + "/"
                qs_bytes = scope.get("query_string") or b""
                if isinstance(qs_bytes, (bytes, bytearray)) and qs_bytes:
                    qs_str = bytes(qs_bytes).decode("latin-1")
                    if not qs_str.isascii() or "\r" in qs_str or "\n" in qs_str or "\x00" in qs_str:
                        return "bad_request", None
                    canonical = f"{canonical}?{qs_str}"
                return "redirect", canonical

        return "pass", None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method") or "").upper()
        head_only = method == "HEAD"
        path_str = str(scope.get("path") or "")
        if method == "POST" and path_str == "/api/v1/submit":
            if not self.enable_submit:
                await self._send_json(send, status=404, payload={"error": "not found"})
                return
        elif method not in {"GET", "HEAD"}:
            await self._send_json(
                send,
                status=405,
                payload={"error": "method not allowed"},
                extra_headers=[(b"allow", b"GET, HEAD")],
            )
            return

        verdict, redirect_loc = self._inspect_path(scope)
        if verdict == "bad_request":
            await self._send_json(send, status=400, payload={"error": "bad request"}, head_only=head_only)
            return
        if verdict == "forbidden":
            await self._send_json(send, status=403, payload={"error": "forbidden path"}, head_only=head_only)
            return
        if verdict == "not_found":
            await self._send_json(send, status=404, payload={"error": "not found"}, head_only=head_only)
            return
        if verdict == "redirect" and redirect_loc is not None:
            await send(
                {
                    "type": "http.response.start",
                    "status": 307,
                    "headers": [
                        (b"location", redirect_loc.encode("ascii")),
                        (b"content-length", b"0"),
                        (b"x-content-type-options", b"nosniff"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return

        response_started = False

        async def wrapped_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 200))
                raw_headers = list(message.get("headers") or [])
                has_nosniff = any(k.lower() == b"x-content-type-options" for k, _ in raw_headers)
                if status_code in {301, 302, 303, 307, 308}:
                    fixed_headers: list[tuple[bytes, bytes]] = []
                    for k, v in raw_headers:
                        if k.lower() == b"location":
                            loc_str = v.decode("latin-1")
                            fixed_loc = _canonical_redirect_location(loc_str)
                            fixed_headers.append((k, fixed_loc.encode("ascii")))
                        else:
                            fixed_headers.append((k, v))
                    raw_headers = fixed_headers
                if not has_nosniff:
                    raw_headers.append((b"x-content-type-options", b"nosniff"))
                message = {**message, "headers": raw_headers}
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, wrapped_send)
        except Exception:
            if not response_started:
                await self._send_json(
                    send,
                    status=500,
                    payload={"error": "internal server error"},
                    head_only=head_only,
                )
            else:
                _LOGGER.exception("unhandled exception after ASGI response started")


_API_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def _api_json(status_code: int, content: dict[str, Any]) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=content, headers=_API_HEADERS)


def _cached_api_json_response(
    request: Request,
    *,
    etag_commit: str,
    route_key: str,
    payload: dict[str, Any],
) -> Response:
    etag = compute_feed_etag(etag_commit, route_key)
    cache_headers = {
        "ETag": etag,
        "Cache-Control": CACHE_CONTROL_PUBLIC,
        "X-Content-Type-Options": "nosniff",
    }
    if etag_matches(request.headers.get("if-none-match"), etag):
        return Response(content=b"", status_code=304, headers=cache_headers)
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return Response(
        content=b"" if request.method == "HEAD" else body,
        status_code=200,
        media_type="application/json",
        headers={**cache_headers, "Content-Length": str(len(body))},
    )


def _resolve_fts_db_path(
    db_path: Path,
    *,
    fts_db: str | Path | None = None,
    enable_api: bool | None = None,
    expected_commit: str | None = None,
) -> tuple[Path | None, tempfile.TemporaryDirectory[str] | None]:
    """Resolve and validate the FTS5 SQLite index path, returning `(fts_path, temp_dir_holder)`."""
    if enable_api is False:
        return None, None

    if fts_db is not None:
        cand = Path(fts_db)
        if cand.is_symlink() or not cand.is_file():
            raise ValueError(f"FTS5 index missing or is a symlink: {cand}")
        if not has_full_map_tables(db_path):
            raise ValueError("a4b_map.sqlite missing required map tables (nodes/links/papers/claims)")
        resolved_fts = cand.resolve(strict=True)
        validate_fts_db(resolved_fts, expected_commit=expected_commit)
        return resolved_fts, None

    default_fts = db_path.parent / FTS_DB_FILENAME
    if default_fts.is_symlink():
        raise ValueError(f"FTS5 index must not be a symlink: {default_fts}")
    if default_fts.exists():
        if not default_fts.is_file():
            raise ValueError(f"FTS5 index is not a regular file: {default_fts}")
        if not has_full_map_tables(db_path):
            raise ValueError("a4b_map.sqlite missing required map tables (nodes/links/papers/claims)")
        resolved_fts = default_fts.resolve(strict=True)
        validate_fts_db(resolved_fts, expected_commit=expected_commit)
        return resolved_fts, None

    if enable_api is True:
        if not has_full_map_tables(db_path):
            raise ValueError("cannot enable API: a4b_map.sqlite missing required map tables")
        tmp_dir = tempfile.TemporaryDirectory(prefix="a4b_fts_")
        try:
            tmp_fts = Path(tmp_dir.name) / FTS_DB_FILENAME
            build_fts_index(db_path, tmp_fts)
            resolved_fts = tmp_fts.resolve(strict=True)
            validate_fts_db(resolved_fts, expected_commit=expected_commit)
            return resolved_fts, tmp_dir
        except Exception:
            tmp_dir.cleanup()
            raise

    return None, None


def _resolve_tiles_db_path(
    db_path: Path,
    *,
    tiles_db_path: str | Path | None = None,
    enable_api: bool | None = None,
) -> Path | None:
    """Resolve optional `map_layout.sqlite` path without failing startup on missing/corrupt DB."""
    if enable_api is False:
        return None
    if tiles_db_path is not None:
        raw = str(tiles_db_path).strip()
        return Path(raw) if raw else None
    env_tiles = os.environ.get("A4B_TILES_DB")
    if env_tiles is not None and env_tiles.strip():
        return Path(env_tiles.strip())
    sibling = db_path.parent / TILES_DB_FILENAME
    if sibling.exists() or sibling.is_symlink():
        return sibling
    if db_path.parent.name == "map":
        release_root_cand = db_path.parent.parent / TILES_DB_FILENAME
        if release_root_cand.exists() or release_root_cand.is_symlink():
            return release_root_cand
    return None


def _cached_tile_bytes_response(
    request: Request,
    *,
    etag: str,
    body: bytes | None,
) -> Response:
    cache_headers = {
        "ETag": etag,
        "Cache-Control": CACHE_CONTROL_PUBLIC,
        "X-Content-Type-Options": "nosniff",
    }
    if body is None or etag_matches(request.headers.get("if-none-match"), etag):
        return Response(content=b"", status_code=304, headers=cache_headers)
    return Response(
        content=b"" if request.method == "HEAD" else body,
        status_code=200,
        media_type="application/json",
        headers={**cache_headers, "Content-Length": str(len(body))},
    )


def create_app(
    bundle_dir: str | Path,
    *,
    status_file: str | Path | None = None,
    fts_db: str | Path | None = None,
    tiles_db_path: str | Path | None = None,
    enable_api: bool | None = None,
    enable_disease_api: bool | None = None,
    query_timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
    progress_steps: int = PROGRESS_HANDLER_STEPS,
    ot_api_url: str | None = DEFAULT_OT_API_URL,
    ot_local_dir: str | Path | None = None,
    ot_release: str | None = None,
    ot_cache_dir: str | Path | None = None,
    ot_cache_max_bytes: int = DEFAULT_OT_CACHE_MAX_BYTES,
    ot_rate_limit_requests: int = DEFAULT_RATE_LIMIT_REQUESTS,
    ot_rate_limit_window_seconds: float = DEFAULT_RATE_LIMIT_WINDOW_SECONDS,
    ot_upstream_rate_limit_requests: int = DEFAULT_UPSTREAM_RATE_LIMIT_REQUESTS,
    ot_upstream_rate_limit_window_seconds: float = DEFAULT_UPSTREAM_RATE_LIMIT_WINDOW_SECONDS,
    ot_request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    ot_total_fetch_timeout_seconds: float = DEFAULT_TOTAL_FETCH_TIMEOUT_SECONDS,
    ot_fetcher: UpstreamFetcher | None = None,
    trust_proxy_headers: bool = False,
    allow_insecure_local_ot_for_tests: bool = False,
    enable_submit: bool | None = None,
    submit_queue_db: str | Path | None = None,
    submit_repo_root: str | Path | None = None,
    submit_token_verifier: Any = None,
    submit_paper_text_provider: Any = None,
    submit_auth_cache_ttl_seconds: float | None = None,
    submit_negative_auth_cache_ttl_seconds: float | None = None,
    submit_auth_clock: Any = None,
    submit_fetch_paper_text: bool | None = None,
    submit_verify_licence: bool | None = None,
    submit_verify_sources: bool | None = None,
    submit_max_active_papers_per_account: int | None = None,
    submit_max_active_bytes_per_account: int | None = None,
) -> ASGIApp:
    """Validate `bundle_dir` and return the configured FastAPI/Starlette ASGI app."""
    site_dir, db_path = validate_bundle_dir(bundle_dir)
    health_meta = read_health_payload(db_path, check_evidence_summary=False)
    status_path = Path(status_file) if status_file is not None else None
    build_commit = str(health_meta["build_commit"])
    fts_path, tmp_fts_dir = _resolve_fts_db_path(
        db_path,
        fts_db=fts_db,
        enable_api=enable_api,
        expected_commit=build_commit,
    )
    resolved_tiles_db = _resolve_tiles_db_path(
        db_path,
        tiles_db_path=tiles_db_path,
        enable_api=enable_api,
    )

    disease_api_active = (
        False
        if enable_api is False
        else (enable_disease_api if enable_disease_api is not None else (fts_path is not None))
    )

    disease_service: DiseaseViewService | None = None
    tmp_ot_cache_dir: tempfile.TemporaryDirectory[str] | None = None
    if disease_api_active:
        if ot_cache_dir is None:
            tmp_ot_cache_dir = tempfile.TemporaryDirectory(prefix="a4b_ot_cache_")
            resolved_cache_dir = Path(tmp_ot_cache_dir.name)
        else:
            resolved_cache_dir = Path(ot_cache_dir)
        try:
            disease_service = DiseaseViewService(
                site_dir=site_dir,
                db_path=db_path,
                cache_dir=resolved_cache_dir,
                cache_max_bytes=ot_cache_max_bytes,
                ot_api_url=ot_api_url,
                ot_local_dir=ot_local_dir,
                ot_release=ot_release,
                ot_fetcher=ot_fetcher,
                request_timeout_seconds=ot_request_timeout_seconds,
                total_fetch_timeout_seconds=ot_total_fetch_timeout_seconds,
                query_timeout_seconds=query_timeout_seconds,
                progress_steps=progress_steps,
                rate_limit_requests=ot_rate_limit_requests,
                rate_limit_window_seconds=ot_rate_limit_window_seconds,
                upstream_rate_limit_requests=ot_upstream_rate_limit_requests,
                upstream_rate_limit_window_seconds=ot_upstream_rate_limit_window_seconds,
                trust_proxy_headers=trust_proxy_headers,
                allow_insecure_local_for_tests=allow_insecure_local_ot_for_tests,
            )
        except Exception:
            if tmp_ot_cache_dir is not None:
                tmp_ot_cache_dir.cleanup()
            raise

    fastapi_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    if tmp_fts_dir is not None:
        weakref.finalize(fastapi_app, tmp_fts_dir.cleanup)
    if tmp_ot_cache_dir is not None:
        weakref.finalize(fastapi_app, tmp_ot_cache_dir.cleanup)

    submit_enabled = (
        False
        if enable_api is False
        else (
            bool(enable_submit)
            if enable_submit is not None
            else (os.environ.get("A4B_SUBMIT_ENABLE", "0").strip() == "1")
        )
    )
    submit_service = None
    if submit_enabled:
        from a4b.server.submit import (
            DEFAULT_AUTH_CACHE_TTL_SECONDS,
            DEFAULT_MAX_ACTIVE_BYTES_PER_ACCOUNT,
            DEFAULT_MAX_ACTIVE_PAPERS_PER_ACCOUNT,
            DEFAULT_NEGATIVE_AUTH_CACHE_TTL_SECONDS,
            MAX_SUBMIT_BODY_BYTES,
            SubmitAuthError,
            SubmitAuthUnavailableError,
            SubmitBadRequestError,
            SubmitPayloadTooLargeError,
            SubmitQuotaExceededError,
            SubmitService,
        )

        raw_qdb = submit_queue_db if submit_queue_db is not None else os.environ.get("A4B_SUBMIT_QUEUE_DB")
        if not raw_qdb or not str(raw_qdb).strip():
            raise ValueError("A4B_SUBMIT_QUEUE_DB (or submit_queue_db) is required when submit API is enabled")
        resolved_qdb = Path(str(raw_qdb).strip())
        raw_sroot = submit_repo_root if submit_repo_root is not None else os.environ.get("A4B_SUBMIT_REPO_ROOT")
        resolved_fetch_text = (
            bool(submit_fetch_paper_text)
            if submit_fetch_paper_text is not None
            else (os.environ.get("A4B_SUBMIT_FETCH_TEXT", "1").strip() == "1")
        )
        max_papers_acct = (
            submit_max_active_papers_per_account
            if submit_max_active_papers_per_account is not None
            else int(
                os.environ.get(
                    "A4B_SUBMIT_MAX_ACTIVE_PAPERS_PER_ACCOUNT",
                    str(DEFAULT_MAX_ACTIVE_PAPERS_PER_ACCOUNT),
                )
            )
        )
        max_bytes_acct = (
            submit_max_active_bytes_per_account
            if submit_max_active_bytes_per_account is not None
            else int(
                os.environ.get(
                    "A4B_SUBMIT_MAX_ACTIVE_BYTES_PER_ACCOUNT",
                    str(DEFAULT_MAX_ACTIVE_BYTES_PER_ACCOUNT),
                )
            )
        )
        submit_service = SubmitService(
            queue_db_path=resolved_qdb,
            repo_root=raw_sroot,
            token_verifier=submit_token_verifier,
            paper_text_provider=submit_paper_text_provider,
            auth_cache_ttl_seconds=(
                submit_auth_cache_ttl_seconds
                if submit_auth_cache_ttl_seconds is not None
                else DEFAULT_AUTH_CACHE_TTL_SECONDS
            ),
            negative_auth_cache_ttl_seconds=(
                submit_negative_auth_cache_ttl_seconds
                if submit_negative_auth_cache_ttl_seconds is not None
                else DEFAULT_NEGATIVE_AUTH_CACHE_TTL_SECONDS
            ),
            auth_clock=submit_auth_clock or __import__("time").monotonic,
            fetch_paper_text=resolved_fetch_text,
            verify_licence=(True if submit_verify_licence is None else bool(submit_verify_licence)),
            verify_sources=(True if submit_verify_sources is None else bool(submit_verify_sources)),
            max_active_papers_per_account=max_papers_acct,
            max_active_bytes_per_account=max_bytes_acct,
        )

    @fastapi_app.exception_handler(RequestValidationError)
    async def _on_validation_error(request: Request, _exc: RequestValidationError) -> JSONResponse:
        return _api_json(400, {"error": "bad request"})

    @fastapi_app.exception_handler(StarletteHTTPException)
    async def _on_http_exc(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        status_code = int(exc.status_code)
        msg = "not found" if status_code == 404 else "request error"
        return _api_json(status_code, {"error": msg})

    def _feed_error_response(status_code: int, message: str, *, retry_after: str | None = None) -> JSONResponse:
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if retry_after is not None:
            headers["Retry-After"] = retry_after
        return JSONResponse(status_code=status_code, content={"error": message}, headers=headers)

    def _serve_feed_response(
        request: Request,
        route_key: str,
        builder: Any,
        *,
        exists_check: Any = None,
    ) -> Response:
        etag = compute_feed_etag(build_commit, route_key)
        try:
            if etag_matches(request.headers.get("if-none-match"), etag):
                if exists_check is not None:
                    exists_check()
                return Response(
                    content=b"",
                    status_code=304,
                    headers={
                        "ETag": etag,
                        "Cache-Control": CACHE_CONTROL_PUBLIC,
                        "X-Content-Type-Options": "nosniff",
                    },
                )
            payload = builder()
        except InvalidFeedIdError:
            return _feed_error_response(400, "invalid feed identifier")
        except FeedNotFoundError:
            return _feed_error_response(404, "feed target not found")
        except FeedTimeoutError:
            return _feed_error_response(503, "feed query timed out", retry_after="5")
        except Exception:
            _LOGGER.exception("unexpected feed generation error for %s", route_key)
            return _feed_error_response(500, "internal server error")

        body = b"" if request.method == "HEAD" else payload
        return Response(
            content=body,
            status_code=200,
            headers={
                "Content-Type": ATOM_CONTENT_TYPE,
                "Content-Length": str(len(payload)),
                "ETag": etag,
                "Cache-Control": CACHE_CONTROL_PUBLIC,
                "X-Content-Type-Options": "nosniff",
            },
        )

    @fastapi_app.api_route("/health", methods=["GET", "HEAD"])
    def health() -> JSONResponse:
        try:
            payload = read_health_payload(
                db_path,
                check_evidence_summary=False,
                timeout_seconds=query_timeout_seconds,
                progress_steps=progress_steps,
            )
            deploy_info = read_deploy_status(status_path)
        except Exception:
            return JSONResponse(
                status_code=500,
                content={"error": "health check failed"},
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-A4B-Server": "1"},
            )
        return JSONResponse(
            status_code=200,
            content={**payload, **deploy_info},
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-A4B-Server": "1"},
        )

    if fts_path is not None:
        @fastapi_app.api_route("/api/health", methods=["GET", "HEAD"])
        def api_health() -> JSONResponse:
            try:
                map_info = read_health_payload(
                    db_path,
                    check_evidence_summary=False,
                    timeout_seconds=query_timeout_seconds,
                    progress_steps=progress_steps,
                )
                fts_info = validate_fts_db(
                    fts_path,
                    expected_commit=map_info["build_commit"],
                    timeout_seconds=query_timeout_seconds,
                    progress_steps=progress_steps,
                )
            except QueryTimeoutError:
                return _api_json(503, {"error": "query timed out"})
            except Exception:
                return _api_json(503, {"error": "api unavailable"})
            return _api_json(
                200,
                {
                    "ok": True,
                    "status": "ok",
                    "api_version": API_VERSION,
                    "build_commit": map_info["build_commit"],
                    "built_at": map_info["built_at"],
                    "indexed_nodes": fts_info["node_count"],
                    "indexed_links": fts_info["link_count"],
                    "disease_views": disease_service is not None,
                },
            )

        @fastapi_app.api_route("/api/search", methods=["GET", "HEAD"])
        def api_search(request: Request) -> JSONResponse:
            qp = request.query_params
            try:
                result = query_fts_search(
                    fts_path,
                    q=qp.get("q", ""),
                    kind=qp.get("kind", "all"),
                    page=qp.get("page", "1"),  # type: ignore[arg-type]
                    view=qp.get("view", "strict"),
                    timeout_seconds=query_timeout_seconds,
                    progress_steps=progress_steps,
                )
                assert_no_quote_fields(result)
            except InvalidQueryError as exc:
                return _api_json(400, {"error": str(exc)})
            except QueryTimeoutError:
                return _api_json(503, {"error": "query timed out"})
            except Exception:
                return _api_json(500, {"error": "internal server error"})
            return _api_json(200, result)

        @fastapi_app.api_route("/api/links", methods=["GET", "HEAD"])
        def api_links(request: Request) -> JSONResponse:
            qp = request.query_params
            try:
                result = query_node_links(
                    db_path,
                    node=qp.get("node", ""),
                    page=qp.get("page", "1"),  # type: ignore[arg-type]
                    view=qp.get("view", "strict"),
                    orthologs=qp.get("orthologs", "0"),
                    timeout_seconds=query_timeout_seconds,
                    progress_steps=progress_steps,
                )
                assert_no_quote_fields(result)
            except InvalidQueryError as exc:
                return _api_json(400, {"error": str(exc)})
            except QueryTimeoutError:
                return _api_json(503, {"error": "query timed out"})
            except Exception:
                return _api_json(500, {"error": "internal server error"})
            return _api_json(200, result)

        @fastapi_app.api_route("/api/bundle/{bundle_id}", methods=["GET", "HEAD"])
        def api_bundle(request: Request, bundle_id: str) -> JSONResponse:
            qp = request.query_params
            try:
                result = query_bundle_members(
                    db_path,
                    bundle_id=bundle_id,
                    page=qp.get("page", "1"),
                    timeout_seconds=query_timeout_seconds,
                    progress_steps=progress_steps,
                )
                assert_no_quote_fields(result)
            except InvalidQueryError as exc:
                return _api_json(400, {"error": str(exc)})
            except KeyError:
                return _api_json(404, {"error": "bundle not found"})
            except QueryTimeoutError:
                return _api_json(503, {"error": "query timed out"})
            except Exception:
                return _api_json(500, {"error": "internal server error"})
            return _api_json(200, result)

        @fastapi_app.api_route("/api/unresolved", methods=["GET", "HEAD"])
        def api_unresolved(request: Request) -> JSONResponse:
            qp = request.query_params
            try:
                result = query_unresolved_candidates(
                    db_path,
                    page=qp.get("page", "1"),  # type: ignore[arg-type]
                    timeout_seconds=query_timeout_seconds,
                    progress_steps=progress_steps,
                )
                assert_no_quote_fields(result)
            except InvalidQueryError as exc:
                return _api_json(400, {"error": str(exc)})
            except QueryTimeoutError:
                return _api_json(503, {"error": "query timed out"})
            except Exception:
                return _api_json(500, {"error": "internal server error"})
            return _api_json(200, result)

        @fastapi_app.api_route("/api/papers", methods=["GET", "HEAD"])
        def api_papers(request: Request) -> JSONResponse:
            qp = request.query_params
            try:
                result = list_papers(
                    db_path,
                    q=qp.get("q"),
                    contributor=qp.get("contributor"),
                    sort=qp.get("sort", "recent"),
                    limit=qp.get("limit", PAPER_API_DEFAULT_LIMIT),
                    offset=qp.get("offset", 0),
                    timeout_seconds=query_timeout_seconds,
                    progress_steps=progress_steps,
                )
            except InvalidQueryError as exc:
                return _api_json(400, {"error": str(exc)})
            except QueryTimeoutError:
                return _api_json(503, {"error": "query timed out"})
            except Exception:
                return _api_json(500, {"error": "internal server error"})
            return _api_json(200, result)

        @fastapi_app.api_route("/api/paper/{pmcid}", methods=["GET", "HEAD"])
        def api_paper(pmcid: str) -> JSONResponse:
            try:
                result = get_paper(
                    db_path,
                    pmcid,
                    timeout_seconds=query_timeout_seconds,
                    progress_steps=progress_steps,
                )
            except InvalidQueryError as exc:
                return _api_json(400, {"error": str(exc)})
            except QueryTimeoutError:
                return _api_json(503, {"error": "query timed out"})
            except Exception:
                return _api_json(500, {"error": "internal server error"})
            if result is None:
                return _api_json(404, {"error": "paper not found"})
            return _api_json(200, result)

        @fastapi_app.api_route("/api/contributor/{handle}", methods=["GET", "HEAD"])
        def api_contributor(request: Request, handle: str) -> JSONResponse:
            qp = request.query_params
            try:
                result = get_contributor(
                    db_path,
                    handle,
                    limit=qp.get("limit", PAPER_API_DEFAULT_LIMIT),
                    offset=qp.get("offset", 0),
                    timeout_seconds=query_timeout_seconds,
                    progress_steps=progress_steps,
                )
            except InvalidQueryError as exc:
                return _api_json(400, {"error": str(exc)})
            except QueryTimeoutError:
                return _api_json(503, {"error": "query timed out"})
            except Exception:
                return _api_json(500, {"error": "internal server error"})
            if result is None:
                return _api_json(404, {"error": "contributor not found"})
            return _api_json(200, result)

        @fastapi_app.api_route("/api/v1/diseases", methods=["GET", "HEAD"])
        def api_v1_diseases(request: Request) -> Response:
            qp = request.query_params
            try:
                raw_q = qp.get("q")
                norm_q = validate_substring_query(raw_q) or ""
                norm_sort = validate_disease_sort(qp.get("sort", "claims"))
                commit, result = list_diseases(
                    db_path,
                    q=raw_q,
                    sort=norm_sort,
                    limit=qp.get("limit", PAPER_API_DEFAULT_LIMIT),
                    offset=qp.get("offset", 0),
                    timeout_seconds=query_timeout_seconds,
                    progress_steps=progress_steps,
                )
            except InvalidQueryError as exc:
                return _api_json(400, {"error": str(exc)})
            except QueryTimeoutError:
                return _api_json(503, {"error": "query timed out"})
            except DatabaseUnavailableError as exc:
                return _api_json(503, {"error": str(exc)})
            except Exception:
                return _api_json(500, {"error": "internal server error"})
            route_key = (
                f"/api/v1/diseases?limit={result['limit']}&offset={result['offset']}"
                f"&q={urllib.parse.quote(norm_q, safe='')}&sort={result['sort']}"
            )
            return _cached_api_json_response(request, etag_commit=commit, route_key=route_key, payload=result)

        @fastapi_app.api_route("/api/v1/diseases/{disease_id}", methods=["GET", "HEAD"])
        def api_v1_disease_detail(request: Request, disease_id: str) -> Response:
            qp = request.query_params
            try:
                commit, result = get_disease(
                    db_path,
                    disease_id,
                    limit=qp.get("limit", PAPER_API_DEFAULT_LIMIT),
                    offset=qp.get("offset", 0),
                    timeout_seconds=query_timeout_seconds,
                    progress_steps=progress_steps,
                )
            except InvalidQueryError as exc:
                return _api_json(400, {"error": str(exc)})
            except QueryTimeoutError:
                return _api_json(503, {"error": "query timed out"})
            except DatabaseUnavailableError as exc:
                return _api_json(503, {"error": str(exc)})
            except Exception:
                return _api_json(500, {"error": "internal server error"})
            if result is None:
                return _api_json(404, {"error": "disease not found"})
            route_key = (
                f"/api/v1/diseases/{result['disease_id']}"
                f"?limit={result['limit']}&offset={result['offset']}"
            )
            return _cached_api_json_response(request, etag_commit=commit, route_key=route_key, payload=result)

        @fastapi_app.api_route("/api/v1/nodes/{node_id}", methods=["GET", "HEAD"])
        def api_v1_node_detail(request: Request, node_id: str) -> Response:
            qp = request.query_params
            try:
                commit, result = get_node(
                    db_path,
                    node_id,
                    limit=qp.get("limit", PAPER_API_DEFAULT_LIMIT),
                    offset=qp.get("offset", 0),
                    timeout_seconds=query_timeout_seconds,
                    progress_steps=progress_steps,
                )
            except InvalidQueryError as exc:
                return _api_json(400, {"error": str(exc)})
            except QueryTimeoutError:
                return _api_json(503, {"error": "query timed out"})
            except DatabaseUnavailableError as exc:
                return _api_json(503, {"error": str(exc)})
            except Exception:
                return _api_json(500, {"error": "internal server error"})
            if result is None:
                return _api_json(404, {"error": "node not found"})
            route_key = (
                f"/api/v1/nodes/{result['node_id']}"
                f"?limit={result['limit']}&offset={result['offset']}"
            )
            return _cached_api_json_response(request, etag_commit=commit, route_key=route_key, payload=result)

    if disease_service is not None:
        @fastapi_app.api_route("/api/disease", methods=["GET", "HEAD"])
        def api_disease(request: Request) -> Response:
            qp = request.query_params
            id_vals = qp.getlist("id")
            if len(id_vals) != 1:
                return _api_json(400, {"error": "invalid disease id; expected MONDO_0000000"})
            client_ip = extract_client_ip(request, trust_proxy_headers=trust_proxy_headers)
            try:
                body = disease_service.get_disease_view_json(id_vals[0], client_ip=client_ip)
            except InvalidQueryError as exc:
                return _api_json(400, {"error": str(exc)})
            except RateLimitExceededError as exc:
                return JSONResponse(
                    status_code=429,
                    content={"error": str(exc)},
                    headers={**_API_HEADERS, "Retry-After": str(exc.retry_after)},
                )
            except UpstreamBusyError as exc:
                return JSONResponse(
                    status_code=503,
                    content={"error": str(exc)},
                    headers={**_API_HEADERS, "Retry-After": str(exc.retry_after)},
                )
            except DiseaseNotFoundError as exc:
                return _api_json(404, {"error": str(exc)})
            except UpstreamTimeoutError:
                return _api_json(504, {"error": "upstream Open Targets request timed out"})
            except (UpstreamFetchError, CacheCorruptionError):
                return _api_json(502, {"error": "upstream Open Targets data unavailable"})
            except QueryTimeoutError:
                return _api_json(503, {"error": "query timed out"})
            except Exception:
                return _api_json(500, {"error": "internal server error"})
            return Response(status_code=200, content=body, media_type="application/json", headers=_API_HEADERS)

        @fastapi_app.api_route("/disease/", methods=["GET", "HEAD"])
        @fastapi_app.api_route("/disease/index.html", methods=["GET", "HEAD"])
        def disease_page(request: Request) -> Response:
            qp = request.query_params
            if "id" in qp:
                id_vals = qp.getlist("id")
                if len(id_vals) != 1:
                    return _api_json(400, {"error": "invalid disease id; expected MONDO_0000000"})
                raw_page_id = id_vals[0]
                norm_page_id = (
                    "MONDO_" + raw_page_id[6:]
                    if isinstance(raw_page_id, str) and raw_page_id.startswith("MONDO:")
                    else raw_page_id
                )
                try:
                    validate_disease_id(norm_page_id)
                except InvalidQueryError as exc:
                    return _api_json(400, {"error": str(exc)})
            page_path = site_dir / "disease" / "index.html"
            if page_path.is_symlink() or not page_path.is_file():
                return _api_json(404, {"error": "not found"})
            resolved = page_path.resolve(strict=True)
            if not resolved.is_relative_to(site_dir):
                return _api_json(403, {"error": "forbidden path"})
            body = resolved.read_bytes()
            headers = {
                "Content-Type": "text/html; charset=utf-8",
                "Content-Length": str(len(body)),
                "X-Content-Type-Options": "nosniff",
            }
            if request.method == "HEAD":
                return Response(content=b"", status_code=200, headers=headers)
            return Response(content=body, status_code=200, headers=headers)

    if submit_service is not None:
        @fastapi_app.post("/api/v1/submit")
        async def api_v1_submit(request: Request) -> JSONResponse:
            cl_header = request.headers.get("content-length")
            if cl_header is not None:
                cl_str = cl_header.strip()
                if not cl_str.isdigit():
                    return _api_json(400, {"error": "invalid Content-Length header"})
                if int(cl_str) > MAX_SUBMIT_BODY_BYTES:
                    return _api_json(413, {"error": "request body exceeds 2 MiB limit"})

            try:
                caller_uid, caller_login, secret_token = await run_in_threadpool(
                    submit_service.authenticate,
                    request.headers.get("authorization"),
                )
            except SubmitAuthError as exc:
                return JSONResponse(
                    status_code=401,
                    content={"error": str(exc)},
                    headers={**_API_HEADERS, "WWW-Authenticate": "Bearer"},
                )
            except SubmitAuthUnavailableError as exc:
                return _api_json(503, {"error": str(exc)})
            except Exception:
                _LOGGER.exception("unexpected error authenticating /api/v1/submit")
                return _api_json(500, {"error": "internal server error"})

            chunks: list[bytes] = []
            total_read = 0
            async for chunk in request.stream():
                if not chunk:
                    continue
                total_read += len(chunk)
                if total_read > MAX_SUBMIT_BODY_BYTES:
                    return _api_json(413, {"error": "request body exceeds 2 MiB limit"})
                chunks.append(chunk)
            raw_body = b"".join(chunks)

            try:
                status_code, payload = await run_in_threadpool(
                    submit_service.submit_authenticated_payload,
                    caller_uid,
                    caller_login,
                    secret_token,
                    raw_body,
                )
            except SubmitQuotaExceededError as exc:
                return JSONResponse(
                    status_code=429,
                    content={"error": str(exc)},
                    headers={**_API_HEADERS, "Retry-After": "300"},
                )
            except SubmitBadRequestError as exc:
                return _api_json(400, {"error": str(exc)})
            except SubmitPayloadTooLargeError as exc:
                return _api_json(413, {"error": str(exc)})
            except Exception:
                _LOGGER.exception("unexpected error in /api/v1/submit")
                return _api_json(500, {"error": "internal server error"})
            return _api_json(status_code, payload)

        @fastapi_app.api_route("/api/v1/submit/{submission_id}", methods=["GET", "HEAD"])
        def api_v1_submit_status(request: Request, submission_id: str) -> Response:
            try:
                record = submit_service.get_submission_status(submission_id)
            except ValueError:
                return _api_json(400, {"error": "invalid submission_id"})
            except Exception:
                _LOGGER.exception("unexpected error in /api/v1/submit status lookup")
                return _api_json(500, {"error": "internal server error"})
            if record is None:
                return _api_json(404, {"error": "submission not found"})
            if request.method == "HEAD":
                body = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
                return Response(
                    content=b"",
                    status_code=200,
                    media_type="application/json",
                    headers={**_API_HEADERS, "Content-Length": str(len(body))},
                )
            return _api_json(200, record)

    if resolved_tiles_db is not None:
        @fastapi_app.api_route("/api/v1/tiles/meta", methods=["GET", "HEAD"])
        def api_v1_tiles_meta(request: Request) -> Response:
            try:
                etag, body = get_tiles_meta(
                    resolved_tiles_db,
                    timeout_seconds=query_timeout_seconds,
                    progress_steps=progress_steps,
                )
            except TilesDatabaseNotFoundError as exc:
                return _api_json(404, {"error": str(exc)})
            except QueryTimeoutError:
                return _api_json(503, {"error": "query timed out"})
            except DatabaseUnavailableError as exc:
                return _api_json(503, {"error": str(exc)})
            except TilesPolicyError:
                return _api_json(500, {"error": "internal server error"})
            except Exception:
                return _api_json(500, {"error": "internal server error"})
            return _cached_tile_bytes_response(request, etag=etag, body=body)

        @fastapi_app.api_route("/api/v1/tiles/{z}/{x}/{y}", methods=["GET", "HEAD"])
        def api_v1_tile(request: Request, z: str, x: str, y: str) -> Response:
            try:
                result = get_tile(
                    resolved_tiles_db,
                    z,
                    x,
                    y,
                    if_none_match=request.headers.get("if-none-match"),
                    etag_matcher=etag_matches,
                    timeout_seconds=query_timeout_seconds,
                    progress_steps=progress_steps,
                )
            except InvalidQueryError as exc:
                return _api_json(400, {"error": str(exc)})
            except TilesDatabaseNotFoundError as exc:
                return _api_json(404, {"error": str(exc)})
            except QueryTimeoutError:
                return _api_json(503, {"error": "query timed out"})
            except DatabaseUnavailableError as exc:
                return _api_json(503, {"error": str(exc)})
            except TilesPolicyError:
                return _api_json(500, {"error": "internal server error"})
            except Exception:
                return _api_json(500, {"error": "internal server error"})
            if result is None:
                return _api_json(404, {"error": "tile not found"})
            etag, body = result
            return _cached_tile_bytes_response(request, etag=etag, body=body)

    if fts_path is not None or disease_service is not None or submit_service is not None or resolved_tiles_db is not None:
        @fastapi_app.api_route("/api/{rest:path}", methods=["GET", "HEAD"])
        def api_not_found(rest: str) -> JSONResponse:
            return _api_json(404, {"error": "not found"})

    @fastapi_app.api_route("/feeds/all.xml", methods=["GET", "HEAD"])
    def feed_all(request: Request) -> Response:
        static_feed = site_dir / "feeds" / "all.xml"

        def _load_or_build() -> bytes:
            if static_feed.exists() and not static_feed.is_symlink() and static_feed.is_file():
                resolved = static_feed.resolve(strict=True)
                if resolved.is_relative_to(site_dir):
                    return resolved.read_bytes()
            return build_all_feed_xml_from_sqlite(db_path)

        return _serve_feed_response(request, "/feeds/all.xml", _load_or_build)

    @fastapi_app.api_route("/feeds/entity/{curie}.xml", methods=["GET", "HEAD"])
    def feed_entity(request: Request, curie: str) -> Response:
        try:
            clean_curie = validate_entity_curie(curie)
        except InvalidFeedIdError:
            return _feed_error_response(400, "invalid feed identifier")
        return _serve_feed_response(
            request,
            f"/feeds/entity/{clean_curie}.xml",
            lambda: build_entity_feed_xml(db_path, clean_curie),
            exists_check=lambda: entity_feed_exists(db_path, clean_curie),
        )

    @fastapi_app.api_route("/feeds/paper/{pmcid}.xml", methods=["GET", "HEAD"])
    def feed_paper(request: Request, pmcid: str) -> Response:
        try:
            clean_pmcid = validate_pmcid(pmcid)
        except InvalidFeedIdError:
            return _feed_error_response(400, "invalid feed identifier")
        return _serve_feed_response(
            request,
            f"/feeds/paper/{clean_pmcid}.xml",
            lambda: build_paper_feed_xml(db_path, clean_pmcid),
            exists_check=lambda: paper_feed_exists(db_path, clean_pmcid),
        )

    @fastapi_app.api_route("/feeds/disease/{mondo_id}.xml", methods=["GET", "HEAD"])
    def feed_disease(request: Request, mondo_id: str) -> Response:
        try:
            clean_mondo = validate_mondo_id(mondo_id)
        except InvalidFeedIdError:
            return _feed_error_response(400, "invalid feed identifier")
        return _serve_feed_response(
            request,
            f"/feeds/disease/{clean_mondo}.xml",
            lambda: build_disease_feed_xml(db_path, clean_mondo),
            exists_check=lambda: disease_feed_exists(db_path, clean_mondo),
        )

    def _lookup_static_index_html(section: str, slug: str) -> Path | str | None:
        if slug in {"", ".", ".."} or "/" in slug or "\\" in slug or "\x00" in slug:
            return "forbidden"
        cur = site_dir
        for part in (section, slug):
            cur = cur / part
            if cur.is_symlink():
                return "forbidden"
            if not cur.exists() or not cur.is_dir():
                return None
            resolved_cur = cur.resolve(strict=True)
            if resolved_cur == site_dir or not resolved_cur.is_relative_to(site_dir):
                return "forbidden"
        candidate = cur / "index.html"
        if candidate.is_symlink():
            return "forbidden"
        if not candidate.is_file():
            return None
        resolved = candidate.resolve(strict=True)
        if resolved == site_dir or not resolved.is_relative_to(site_dir):
            return "forbidden"
        return resolved

    def _dynamic_html_response(request: Request, status_code: int, html_body: str) -> Response:
        cache_control = "public, max-age=60" if status_code == 200 else "no-store"
        headers = {
            "Cache-Control": cache_control,
            "X-Content-Type-Options": "nosniff",
        }
        if request.method == "HEAD":
            encoded_len = len(html_body.encode("utf-8"))
            return Response(
                content=b"",
                status_code=status_code,
                media_type="text/html; charset=utf-8",
                headers={**headers, "Content-Length": str(encoded_len)},
            )
        return HTMLResponse(content=html_body, status_code=status_code, headers=headers)

    @fastapi_app.api_route("/papers/{pmcid}/", methods=["GET", "HEAD"])
    @fastapi_app.api_route("/papers/{pmcid}/index.html", methods=["GET", "HEAD"])
    def paper_html_page(request: Request, pmcid: str) -> Response:
        static_file = _lookup_static_index_html("papers", pmcid)
        if static_file == "forbidden":
            return _api_json(403, {"error": "forbidden path"})
        if isinstance(static_file, Path):
            return FileResponse(
                static_file,
                media_type="text/html; charset=utf-8",
                headers={"X-Content-Type-Options": "nosniff"},
            )
        try:
            status_code, html_body = render_dynamic_paper_html(db_path, pmcid)
        except QueryTimeoutError:
            return _api_json(503, {"error": "query timed out"})
        except Exception:
            _LOGGER.exception("unexpected error rendering paper page for %s", pmcid)
            return _api_json(500, {"error": "internal server error"})
        return _dynamic_html_response(request, status_code, html_body)

    @fastapi_app.api_route("/contributors/{handle}/", methods=["GET", "HEAD"])
    @fastapi_app.api_route("/contributors/{handle}/index.html", methods=["GET", "HEAD"])
    def contributor_html_page(request: Request, handle: str) -> Response:
        static_file = _lookup_static_index_html("contributors", handle)
        if static_file == "forbidden":
            return _api_json(403, {"error": "forbidden path"})
        if isinstance(static_file, Path):
            return FileResponse(
                static_file,
                media_type="text/html; charset=utf-8",
                headers={"X-Content-Type-Options": "nosniff"},
            )
        try:
            status_code, html_body = render_dynamic_contributor_html(db_path, handle)
        except QueryTimeoutError:
            return _api_json(503, {"error": "query timed out"})
        except Exception:
            _LOGGER.exception("unexpected error rendering contributor page for %s", handle)
            return _api_json(500, {"error": "internal server error"})
        return _dynamic_html_response(request, status_code, html_body)

    fastapi_app.mount("/", StaticFiles(directory=site_dir, html=True, follow_symlink=False), name="site")
    return _PathAndMethodGuardMiddleware(fastapi_app, site_dir=site_dir, enable_submit=submit_enabled)


ALLOWED_BIND_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve a site bundle (site/, /health, and /api/*) with FastAPI and uvicorn.")
    parser.add_argument("--bundle", required=True, help="Bundle directory containing site/ and map/")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8090, help="Bind port (default: 8090)")
    parser.add_argument("--status-file", default=None, help="Optional path to deploy status.json")
    parser.add_argument("--fts-db", default=None, help="Optional path to prebuilt FTS5 SQLite index")
    parser.add_argument("--disable-api", action="store_true", help="Serve static site and /health only (no /api/*)")
    parser.add_argument(
        "--ot-api-url",
        default=None,
        help="Open Targets GraphQL URL (or 'off' to disable upstream API; env A4B_OT_API_URL)",
    )
    parser.add_argument(
        "--ot-local-dir",
        default=None,
        help="Optional local Open Targets release directory (env A4B_OT_LOCAL_DIR)",
    )
    parser.add_argument(
        "--ot-release",
        default=None,
        help="Optional pinned Open Targets release version, e.g. 26.09 (env A4B_OT_RELEASE)",
    )
    parser.add_argument(
        "--ot-cache-dir",
        default=None,
        help="Directory for cached on-demand disease views (env A4B_OT_CACHE_DIR)",
    )
    parser.add_argument(
        "--ot-cache-max-bytes",
        type=int,
        default=None,
        help="Maximum total bytes for cached on-demand disease views (env A4B_OT_CACHE_MAX_BYTES)",
    )
    parser.add_argument(
        "--trust-proxy-headers",
        action="store_true",
        help="Trust X-Real-IP / X-Forwarded-For from loopback reverse proxy (env A4B_TRUST_PROXY_HEADERS=1)",
    )
    parser.add_argument(
        "--limit-concurrency",
        type=int,
        default=64,
        help="Maximum concurrent HTTP connections passed to uvicorn (default: 64)",
    )
    parser.add_argument(
        "--enable-submit",
        action="store_true",
        help="Enable /api/v1/submit endpoints (env A4B_SUBMIT_ENABLE=1; default disabled)",
    )
    parser.add_argument(
        "--submit-queue-db",
        default=None,
        help="Path to submit_queue.sqlite (env A4B_SUBMIT_QUEUE_DB)",
    )
    parser.add_argument(
        "--submit-repo-root",
        default=None,
        help="Path to repository checkout for validation schemas and path-leak guard (env A4B_SUBMIT_REPO_ROOT)",
    )
    args = parser.parse_args(argv)

    try:
        if args.host not in ALLOWED_BIND_HOSTS:
            raise ValueError(
                f"refusing non-loopback --host {args.host!r}; only 127.0.0.1, ::1, or localhost is allowed"
            )
        if not (1 <= args.port <= 65535):
            raise ValueError(f"port must be in 1..65535, got {args.port}")
        if args.limit_concurrency < 1:
            raise ValueError(f"limit-concurrency must be >= 1, got {args.limit_concurrency}")

        bundle_path = Path(args.bundle)
        _, db_path = validate_bundle_dir(bundle_path)
        default_fts = db_path.parent / FTS_DB_FILENAME
        enable_api: bool | None = False if args.disable_api else None
        if not args.disable_api and args.fts_db is None and not default_fts.exists() and has_full_map_tables(db_path):
            enable_api = True

        ot_api_url = args.ot_api_url if args.ot_api_url is not None else os.environ.get("A4B_OT_API_URL", DEFAULT_OT_API_URL)
        ot_local_dir = args.ot_local_dir if args.ot_local_dir is not None else os.environ.get("A4B_OT_LOCAL_DIR")
        ot_release = args.ot_release if args.ot_release is not None else os.environ.get("A4B_OT_RELEASE")
        raw_cache_dir = args.ot_cache_dir if args.ot_cache_dir is not None else os.environ.get("A4B_OT_CACHE_DIR")
        ot_cache_dir = Path(raw_cache_dir) if raw_cache_dir else (Path(tempfile.gettempdir()) / "a4b_ot_cache")
        if args.ot_cache_max_bytes is not None:
            ot_cache_max_bytes = args.ot_cache_max_bytes
        elif os.environ.get("A4B_OT_CACHE_MAX_BYTES"):
            ot_cache_max_bytes = int(os.environ["A4B_OT_CACHE_MAX_BYTES"])
        else:
            ot_cache_max_bytes = DEFAULT_OT_CACHE_MAX_BYTES
        trust_proxy = bool(args.trust_proxy_headers or os.environ.get("A4B_TRUST_PROXY_HEADERS") == "1")
        enable_submit: bool | None = (
            False
            if args.disable_api
            else (
                True
                if (args.enable_submit or os.environ.get("A4B_SUBMIT_ENABLE", "0").strip() == "1")
                else False
            )
        )
        submit_queue_db = args.submit_queue_db if args.submit_queue_db is not None else os.environ.get("A4B_SUBMIT_QUEUE_DB")
        submit_repo_root = args.submit_repo_root if args.submit_repo_root is not None else os.environ.get("A4B_SUBMIT_REPO_ROOT")

        app = create_app(
            args.bundle,
            status_file=args.status_file,
            fts_db=args.fts_db,
            enable_api=enable_api,
            ot_api_url=ot_api_url,
            ot_local_dir=ot_local_dir,
            ot_release=ot_release,
            ot_cache_dir=ot_cache_dir,
            ot_cache_max_bytes=ot_cache_max_bytes,
            trust_proxy_headers=trust_proxy,
            enable_submit=enable_submit,
            submit_queue_db=submit_queue_db,
            submit_repo_root=submit_repo_root,
        )
        uvicorn.run(
            app,
            host=args.host,
            port=args.port,
            limit_concurrency=args.limit_concurrency,
            access_log=False,
        )
    except Exception as exc:
        print(f"a4b.server error: {exc}", file=sys.stderr)
        return 1
    return 0


__all__ = [
    "API_VERSION",
    "FTS_DB_FILENAME",
    "InvalidQueryError",
    "QueryTimeoutError",
    "build_fts_index",
    "create_app",
    "main",
    "read_deploy_status",
    "read_health_payload",
    "validate_bundle_dir",
]
