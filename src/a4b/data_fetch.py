"""Pure-stdlib bounded HTTP Range reader for single-member remote ZIP extraction."""

from __future__ import annotations

import bz2
from dataclasses import dataclass
import errno
import functools
import hashlib
import http.client
import ipaddress
import lzma
import os
from pathlib import Path
import re
import socket
import stat
import struct
import tempfile
from typing import Any
import urllib.error
from urllib.parse import urljoin, urlparse
import urllib.request
import zlib

from a4b._common import USER_AGENT

# Size policy tiers (bytes)
MAX_COMMITTED_SAMPLE_SHEET_BYTES = 1 * 1024 * 1024  # 1 MiB (committed inside datasets/<ID>/)
MAX_REMOTE_ARCHIVE_MEMBER_BYTES = 512 * 1024 * 1024  # 512 MiB (extracted member staged in --input-dir)
MAX_STAGED_FILE_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB (staged file under --input-dir)

DEFAULT_INITIAL_TAIL_BYTES = 4096
DEFAULT_MAX_TAIL_BYTES = 128 * 1024
DEFAULT_MAX_CD_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_REDIRECTS = 3

_EOCD_SIG = b"PK\x05\x06"
_ZIP64_LOC_SIG = b"PK\x06\x07"
_ZIP64_EOCD_SIG = b"PK\x06\x06"
_CD_SIG = b"PK\x01\x02"
_LFH_SIG = b"PK\x03\x04"

_EOCD_STRUCT = struct.Struct("<4sHHHHIIH")
_ZIP64_LOC_STRUCT = struct.Struct("<4sIQI")
_ZIP64_EOCD_STRUCT = struct.Struct("<4sQHHIIQQQQ")
_CD_STRUCT = struct.Struct("<4sHHHHHHIIIHHHHHII")
_LFH_STRUCT = struct.Struct("<4sHHHHHIIIHH")

_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class DataFetchError(ValueError):
    """Base error for remote dataset member fetching."""


class InsecureSourceError(DataFetchError):
    """Raised when a source URL violates HTTPS/SSRF policy."""


class _HttpStatusError(DataFetchError):
    """Internal error preserving HTTP status code from urllib HTTPError."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class RangeNotSupportedError(DataFetchError):
    """Raised when the remote server does not honor bounded HTTP Range requests."""


class CorruptZipError(DataFetchError):
    """Raised when remote ZIP headers, offsets, or CRC-32 checks are corrupt."""


class UnsafeZipMemberError(DataFetchError):
    """Raised when a ZIP member is a symlink, path-traversal entry, encrypted, or exceeds byte caps."""


class ChecksumMismatchError(DataFetchError):
    """Raised when extracted member size or SHA-256 does not match the pinned manifest expectation."""


@dataclass(frozen=True)
class RemoteZipFetchResult:
    url: str
    member_name: str
    sha256: str
    bytes: int
    compressed_bytes: int
    archive_bytes: int
    bytes_downloaded: int
    range_requests: int
    dest_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "member_name": self.member_name,
            "sha256": self.sha256,
            "bytes": self.bytes,
            "compressed_bytes": self.compressed_bytes,
            "archive_bytes": self.archive_bytes,
            "bytes_downloaded": self.bytes_downloaded,
            "range_requests": self.range_requests,
            "dest_path": self.dest_path,
        }


def validate_safe_relative_name(name: str, label: str = "archive member") -> str:
    """Validate that `name` is a plain relative POSIX path without traversal, drive prefixes, or NUL bytes."""
    if not isinstance(name, str) or not name:
        raise UnsafeZipMemberError(f"{label} must be a non-empty relative path, got {name!r}")
    if "\x00" in name:
        raise UnsafeZipMemberError(f"{label} contains NUL byte: {name!r}")
    if "://" in name:
        raise UnsafeZipMemberError(f"{label} must not contain URL scheme: {name!r}")
    if name.startswith("/") or name.startswith("\\") or "\\" in name:
        raise UnsafeZipMemberError(f"{label} must be a relative POSIX path without leading '/' or '\\': {name!r}")
    if name.endswith("/"):
        raise UnsafeZipMemberError(f"{label} must name a file, not a directory: {name!r}")
    parts = name.split("/")
    if len(parts[0]) >= 2 and parts[0][1] == ":":
        raise UnsafeZipMemberError(f"{label} uses forbidden drive prefix: {name!r}")
    if any(part in ("", ".", "..") for part in parts):
        raise UnsafeZipMemberError(f"{label} uses path traversal or empty path segments: {name!r}")
    return name


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse canonical IPv4/IPv6 or non-canonical BSD/POSIX IPv4 host literals."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        packed = socket.inet_aton(host)
    except OSError:
        return None
    return ipaddress.IPv4Address(packed)


def _is_canonical_loopback_host(host: str) -> bool:
    return host in _LOOPBACK_HOSTS or host.endswith(".localhost")


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_loopback: bool) -> bool:
    check_ip = getattr(ip, "ipv4_mapped", None) or ip
    if allow_loopback and check_ip.is_loopback:
        return False
    return (
        check_ip.is_private
        or check_ip.is_loopback
        or check_ip.is_link_local
        or check_ip.is_reserved
        or check_ip.is_multicast
        or check_ip.is_unspecified
        or not check_ip.is_global
    )


def _resolve_and_validate_host(
    url: str, *, allow_loopback_http: bool = False
) -> tuple[str, int, list[tuple[int, int, int, str, tuple[Any, ...]]]]:
    """Resolve `url` host via DNS and validate all returned IPs against SSRF ranges."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    allow_loopback = allow_loopback_http and _is_canonical_loopback_host(host)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise DataFetchError(f"DNS resolution failed for {host!r}: {exc}") from exc
    if not infos:
        raise DataFetchError(f"DNS resolution returned no addresses for {host!r}")
    for _af, _socktype, _proto, _canonname, sockaddr in infos:
        addr_str = sockaddr[0].split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(addr_str)
        except ValueError as exc:
            raise InsecureSourceError(f"Unparseable resolved address {addr_str!r} for {host!r}") from exc
        if _is_disallowed_ip(ip, allow_loopback=allow_loopback):
            raise InsecureSourceError(f"Remote host {host!r} resolved to disallowed IP address {ip}")
    return host, port, infos


def validate_remote_url(url: str, *, allow_loopback_http: bool = False) -> str:
    """Validate that `url` uses https:// (or explicit loopback http:// in tests) with no credentials or private IPs."""
    if not isinstance(url, str) or not url.strip():
        raise InsecureSourceError("Remote URL must be a non-empty https:// URL")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
        raise InsecureSourceError("Remote URL must not contain whitespace or control characters")
    parsed = urlparse(url)
    if parsed.username or parsed.password or "@" in (parsed.netloc or ""):
        raise InsecureSourceError("Remote URL must not contain embedded credentials")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise InsecureSourceError(f"Invalid port in remote URL: {exc}") from exc
    if parsed.scheme not in ("http", "https"):
        raise InsecureSourceError(f"Remote URL must use https://, got {parsed.scheme!r}")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise InsecureSourceError(f"Remote URL has no hostname: {url!r}")
    if "%" in host:
        raise InsecureSourceError(f"Remote URL hostname must not contain '%' zone identifiers: {host!r}")
    is_loopback = _is_canonical_loopback_host(host)
    if parsed.scheme == "http" and not (allow_loopback_http and is_loopback):
        raise InsecureSourceError(f"Insecure http:// URL refused (https:// required): {url!r}")
    if not (allow_loopback_http and is_loopback):
        if is_loopback:
            raise InsecureSourceError(f"Loopback remote hosts are refused ({host!r})")
        ip = _parse_ip_literal(host)
        if ip is not None:
            raise InsecureSourceError(f"IP-literal remote hosts are refused ({host!r})")
    return url


class _PinnedConnectionMixin:
    def _connect_pinned(self) -> socket.socket:
        if getattr(self, "_tunnel_host", None):
            raise InsecureSourceError("Proxy tunneling is unsupported for pinned remote fetches")
        host_key = (self.host.lower().rstrip("."), int(self.port))
        infos = self._pinned_addrs.get(host_key)
        if not infos:
            raise InsecureSourceError(f"Missing pinned DNS resolution for {self.host!r}:{self.port}")
        last_exc: OSError | None = None
        for af, socktype, proto, _canonname, sockaddr in infos:
            sock: socket.socket | None = None
            try:
                sock = socket.socket(af, socktype, proto)
                if self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                    sock.settimeout(self.timeout)
                if getattr(self, "source_address", None):
                    sock.bind(self.source_address)
                sock.connect(sockaddr)
                return sock
            except OSError as exc:
                last_exc = exc
                if sock is not None:
                    sock.close()
        assert last_exc is not None
        raise last_exc


class _PinnedHTTPConnection(_PinnedConnectionMixin, http.client.HTTPConnection):
    def __init__(self, host: str, *args: Any, pinned_addrs: dict[tuple[str, int], list[Any]], **kwargs: Any) -> None:
        self._pinned_addrs = pinned_addrs
        super().__init__(host, *args, **kwargs)

    def connect(self) -> None:
        import sys

        sys.audit("http.client.connect", self, self.host, self.port)
        self.sock = self._connect_pinned()
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as exc:
            if exc.errno != errno.ENOPROTOOPT:
                raise


class _PinnedHTTPSConnection(_PinnedConnectionMixin, http.client.HTTPSConnection):
    def __init__(self, host: str, *args: Any, pinned_addrs: dict[tuple[str, int], list[Any]], **kwargs: Any) -> None:
        self._pinned_addrs = pinned_addrs
        super().__init__(host, *args, **kwargs)

    def connect(self) -> None:
        import sys

        sys.audit("http.client.connect", self, self.host, self.port)
        self.sock = self._connect_pinned()
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as exc:
            if exc.errno != errno.ENOPROTOOPT:
                raise
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, pinned_addrs: dict[tuple[str, int], list[Any]]) -> None:
        super().__init__()
        self._pinned_addrs = pinned_addrs

    def http_open(self, req: urllib.request.Request):
        factory = functools.partial(_PinnedHTTPConnection, pinned_addrs=self._pinned_addrs)
        return self.do_open(factory, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, pinned_addrs: dict[tuple[str, int], list[Any]]) -> None:
        super().__init__()
        self._pinned_addrs = pinned_addrs

    def https_open(self, req: urllib.request.Request):
        factory = functools.partial(_PinnedHTTPSConnection, pinned_addrs=self._pinned_addrs)
        return self.do_open(factory, req, context=self._context)


class _HttpRangeClient:
    """Bounded HTTP Range client with per-request redirect guard and pinned DNS resolution."""

    def __init__(self, *, allow_loopback_http: bool, max_redirects: int, timeout: float) -> None:
        self.allow_loopback_http = allow_loopback_http
        self.max_redirects = max_redirects
        self.timeout = timeout
        self.bytes_downloaded = 0
        self.range_requests = 0
        self._pinned_addrs: dict[tuple[str, int], list[tuple[int, int, int, str, tuple[Any, ...]]]] = {}
        client = self

        class _RedirectGuard(urllib.request.HTTPRedirectHandler):
            max_redirections = max(max_redirects, 10) + 1

            def __init__(guard_self) -> None:
                super().__init__()
                guard_self._count = 0

            def http_error_302(guard_self, req, fp, code, msg, headers):
                loc = headers.get("location") or headers.get("uri")
                if loc is not None:
                    target = urljoin(req.full_url, loc.strip())
                    try:
                        validate_remote_url(target, allow_loopback_http=allow_loopback_http)
                    except BaseException:
                        fp.close()
                        raise
                return super().http_error_302(req, fp, code, msg, headers)

            http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

            def redirect_request(guard_self, req, fp, code, msg, headers, newurl):
                guard_self._count += 1
                if guard_self._count > max_redirects:
                    raise DataFetchError(f"Exceeded max redirects ({max_redirects}) fetching {req.full_url}")
                validate_remote_url(newurl, allow_loopback_http=allow_loopback_http)
                client._pin_url(newurl)
                return super().redirect_request(req, fp, code, msg, headers, newurl)

        self._redirect_guard = _RedirectGuard()
        handlers: list[urllib.request.BaseHandler] = [
            urllib.request.ProxyHandler({}),
            _PinnedHTTPHandler(self._pinned_addrs),
            _PinnedHTTPSHandler(self._pinned_addrs),
            self._redirect_guard,
        ]
        self._opener = urllib.request.build_opener(*handlers)

    def _pin_url(self, url: str) -> None:
        host, port, infos = _resolve_and_validate_host(url, allow_loopback_http=self.allow_loopback_http)
        self._pinned_addrs[(host, port)] = infos

    def _open(self, req: urllib.request.Request):
        self._redirect_guard._count = 0
        self._pinned_addrs.clear()
        self._pin_url(req.full_url)
        try:
            return self._opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            raise _HttpStatusError(exc.code, f"HTTP {exc.code} fetching {req.full_url}: {exc.reason}") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, DataFetchError):
                raise exc.reason from exc
            raise DataFetchError(f"Network error fetching {req.full_url}: {exc.reason}") from exc

    def probe_archive_size(self, url: str) -> int:
        """Determine total archive byte size and confirm HTTP Range support without downloading the body."""
        head_req = urllib.request.Request(
            url,
            method="HEAD",
            headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
        )
        head_total: int | None = None
        try:
            with self._open(head_req) as resp:
                accept_ranges = (resp.headers.get("Accept-Ranges") or "").strip().lower()
                if accept_ranges == "none":
                    raise RangeNotSupportedError("Remote server explicitly disabled Range requests (Accept-Ranges: none)")
                clen = resp.headers.get("Content-Length")
                if clen is not None and clen.strip().isdigit():
                    head_total = int(clen.strip())
                if accept_ranges == "bytes" and head_total is not None:
                    return head_total
        except _HttpStatusError as exc:
            if exc.status_code not in (405, 501):
                raise
            # Servers may return 405/501 on HEAD; fall through to 1-byte Range probe.

        probe_req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept-Encoding": "identity",
                "Range": "bytes=0-0",
            },
        )
        self.range_requests += 1
        with self._open(probe_req) as resp:
            if resp.status != 206:
                raise RangeNotSupportedError(
                    f"Remote server does not support Range requests (expected 206 Partial Content, got {resp.status})"
                )
            accept_ranges = (resp.headers.get("Accept-Ranges") or "").strip().lower()
            if accept_ranges == "none":
                raise RangeNotSupportedError("Remote server explicitly disabled Range requests (Accept-Ranges: none)")
            cr = resp.headers.get("Content-Range") or ""
            m = _CONTENT_RANGE_RE.fullmatch(cr.strip())
            if m is None:
                raise RangeNotSupportedError(f"Invalid or missing Content-Range header on 206 response: {cr!r}")
            cr_start, cr_end, cr_total = int(m.group(1)), int(m.group(2)), m.group(3)
            if cr_start != 0 or cr_end != 0:
                raise RangeNotSupportedError(f"Server returned unexpected Content-Range {cr!r} for bytes=0-0")
            body = resp.read(2)
            self.bytes_downloaded += len(body)
            if len(body) != 1:
                raise RangeNotSupportedError(f"Expected 1 byte for bytes=0-0 probe, got {len(body)}")
            if cr_total == "*":
                if head_total is not None:
                    return head_total
                raise RangeNotSupportedError("Remote server returned unknown total size '*' in Content-Range")
            return int(cr_total)

    def get_range(self, url: str, start: int, end: int, *, max_bytes: int) -> bytes:
        """Fetch inclusive byte range [start, end] with strict 206, Content-Range, and byte-cap checks."""
        if start < 0 or end < start:
            raise CorruptZipError(f"Invalid byte range [{start}, {end}]")
        expected_len = end - start + 1
        if expected_len > max_bytes:
            raise UnsafeZipMemberError(
                f"Requested byte range ({expected_len} bytes) exceeds hard cap of {max_bytes} bytes"
            )
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept-Encoding": "identity",
                "Range": f"bytes={start}-{end}",
            },
        )
        self.range_requests += 1
        with self._open(req) as resp:
            if resp.status != 206:
                raise RangeNotSupportedError(
                    f"Remote server ignored Range request (expected 206 Partial Content, got {resp.status})"
                )
            accept_ranges = (resp.headers.get("Accept-Ranges") or "").strip().lower()
            if accept_ranges == "none":
                raise RangeNotSupportedError("Remote server disabled Range requests (Accept-Ranges: none)")
            cr = resp.headers.get("Content-Range") or ""
            m = _CONTENT_RANGE_RE.fullmatch(cr.strip())
            if m is None:
                raise RangeNotSupportedError(f"Missing or malformed Content-Range header: {cr!r}")
            cr_start, cr_end = int(m.group(1)), int(m.group(2))
            if cr_start != start or cr_end != end:
                raise RangeNotSupportedError(
                    f"Content-Range {cr!r} does not match requested bytes={start}-{end}"
                )
            buf = bytearray()
            while True:
                to_read = min(65536, expected_len - len(buf) + 1, max_bytes - len(buf) + 1)
                chunk = resp.read(to_read)
                if not chunk:
                    break
                buf.extend(chunk)
                self.bytes_downloaded += len(chunk)
                if len(buf) > max_bytes or len(buf) > expected_len:
                    raise UnsafeZipMemberError(
                        f"Server streamed more bytes ({len(buf)}) than requested ({expected_len}) or cap ({max_bytes})"
                    )
            if len(buf) != expected_len:
                raise CorruptZipError(f"Truncated HTTP Range response: expected {expected_len} bytes, got {len(buf)}")
            return bytes(buf)


@dataclass(frozen=True)
class _CentralDirEntry:
    filename: str
    raw_name: bytes
    flags: int
    method: int
    crc32: int
    comp_size: int
    uncomp_size: int
    ext_attr: int
    local_header_offset: int


def _find_eocd_offset(tail: bytes) -> tuple[int, tuple[bytes, int, int, int, int, int, int, int]]:
    search_end = len(tail)
    while True:
        pos = tail.rfind(_EOCD_SIG, 0, search_end)
        if pos < 0:
            raise CorruptZipError("Corrupt or missing ZIP End of Central Directory (PK\\x05\\x06)")
        if pos + _EOCD_STRUCT.size <= len(tail):
            fields = _EOCD_STRUCT.unpack_from(tail, pos)
            comment_len = fields[7]
            if pos + _EOCD_STRUCT.size + comment_len == len(tail):
                return pos, fields
        search_end = pos


def _parse_cd_entries(cd_bytes: bytes, total_entries: int) -> list[_CentralDirEntry]:
    entries: list[_CentralDirEntry] = []
    offset = 0
    for _ in range(total_entries):
        if offset + _CD_STRUCT.size > len(cd_bytes):
            raise CorruptZipError("Truncated Central Directory entry")
        (
            sig,
            _ver_made,
            _ver_needed,
            flags,
            method,
            _mod_time,
            _mod_date,
            crc32,
            comp_size,
            uncomp_size,
            fname_len,
            extra_len,
            comment_len,
            disk_start,
            _int_attr,
            ext_attr,
            local_header_offset,
        ) = _CD_STRUCT.unpack_from(cd_bytes, offset)
        if sig != _CD_SIG:
            raise CorruptZipError(f"Invalid Central Directory header signature at offset {offset}")
        offset += _CD_STRUCT.size
        end_pos = offset + fname_len + extra_len + comment_len
        if end_pos > len(cd_bytes):
            raise CorruptZipError("Truncated Central Directory variable-length fields")
        raw_name = cd_bytes[offset : offset + fname_len]
        extra = cd_bytes[offset + fname_len : offset + fname_len + extra_len]
        offset = end_pos

        encoding = "utf-8" if (flags & 0x800) else "cp437"
        try:
            filename = raw_name.decode(encoding)
        except UnicodeDecodeError as exc:
            raise CorruptZipError(f"Undecodable ZIP member filename: {exc}") from exc

        if 0xFFFFFFFF in (uncomp_size, comp_size, local_header_offset) or disk_start == 0xFFFF:
            ex_off = 0
            found_z64 = False
            while ex_off + 4 <= len(extra):
                hdr_id, hdr_size = struct.unpack_from("<HH", extra, ex_off)
                ex_off += 4
                if ex_off + hdr_size > len(extra):
                    raise CorruptZipError("Truncated ZIP extra field")
                if hdr_id == 0x0001:
                    zoff = ex_off
                    zend = ex_off + hdr_size
                    if uncomp_size == 0xFFFFFFFF:
                        if zoff + 8 > zend:
                            raise CorruptZipError("Truncated ZIP64 uncompressed size")
                        (uncomp_size,) = struct.unpack_from("<Q", extra, zoff)
                        zoff += 8
                    if comp_size == 0xFFFFFFFF:
                        if zoff + 8 > zend:
                            raise CorruptZipError("Truncated ZIP64 compressed size")
                        (comp_size,) = struct.unpack_from("<Q", extra, zoff)
                        zoff += 8
                    if local_header_offset == 0xFFFFFFFF:
                        if zoff + 8 > zend:
                            raise CorruptZipError("Truncated ZIP64 local header offset")
                        (local_header_offset,) = struct.unpack_from("<Q", extra, zoff)
                        zoff += 8
                    if disk_start == 0xFFFF:
                        if zoff + 4 > zend:
                            raise CorruptZipError("Truncated ZIP64 disk start")
                        (disk_start,) = struct.unpack_from("<I", extra, zoff)
                    found_z64 = True
                    break
                ex_off += hdr_size
            if not found_z64:
                raise CorruptZipError(f"Missing ZIP64 extra field for member {filename!r}")

        if disk_start != 0:
            raise CorruptZipError(f"Multi-disk ZIP archives are unsupported (member {filename!r})")

        entries.append(
            _CentralDirEntry(
                filename=filename,
                raw_name=raw_name,
                flags=flags,
                method=method,
                crc32=crc32,
                comp_size=comp_size,
                uncomp_size=uncomp_size,
                ext_attr=ext_attr,
                local_header_offset=local_header_offset,
            )
        )
    if offset != len(cd_bytes):
        raise CorruptZipError("Central Directory byte size does not match parsed entries")
    return entries


def _decompress_bounded(
    comp_data: bytes,
    method: int,
    flags: int,
    expected_uncomp: int,
    max_bytes: int,
    member_name: str,
) -> bytes:
    if expected_uncomp > max_bytes:
        raise UnsafeZipMemberError(
            f"Member {member_name!r} uncompressed size ({expected_uncomp} bytes) exceeds cap of {max_bytes} bytes"
        )
    if method == 0:
        if len(comp_data) != expected_uncomp:
            raise CorruptZipError(f"Stored member {member_name!r} size mismatch: {len(comp_data)} != {expected_uncomp}")
        return comp_data

    stream_data = comp_data
    if method == 8:
        decomp = zlib.decompressobj(-zlib.MAX_WBITS)
    elif method == 12:
        decomp = bz2.BZ2Decompressor()
    elif method == 14:
        # PKWARE APPNOTE 5.8.8: 2-byte SDK version, 2-byte props size, properties, raw LZMA1 stream.
        if len(comp_data) < 4:
            raise CorruptZipError(f"Truncated LZMA header for member {member_name!r}")
        _, _, prop_size = struct.unpack_from("<BBH", comp_data, 0)
        if prop_size != 5 or len(comp_data) < 4 + prop_size:
            raise CorruptZipError(f"Invalid LZMA properties size ({prop_size}) for member {member_name!r}")
        props = comp_data[4 : 4 + prop_size]
        try:
            flt = lzma._decode_filter_properties(lzma.FILTER_LZMA1, props)
            decomp = lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[flt])
        except (lzma.LZMAError, ValueError) as exc:
            raise CorruptZipError(f"Invalid LZMA filter properties for member {member_name!r}: {exc}") from exc
        stream_data = comp_data[4 + prop_size :]
    else:
        raise DataFetchError(f"Unsupported ZIP compression method {method} for member {member_name!r}")

    out = bytearray()
    chunk_size = 65536
    for pos in range(0, len(stream_data), chunk_size):
        remaining = max_bytes - len(out)
        piece = stream_data[pos : pos + chunk_size]
        try:
            block = decomp.decompress(piece, max_length=remaining + 1)
        except (zlib.error, EOFError, OSError, lzma.LZMAError) as exc:
            raise CorruptZipError(f"Failed to decompress member {member_name!r}: {exc}") from exc
        out.extend(block)
        if len(out) > max_bytes or getattr(decomp, "unconsumed_tail", b""):
            raise UnsafeZipMemberError(
                f"Zip-bomb guard: member {member_name!r} decompression exceeded hard cap of {max_bytes} bytes"
            )
    if method == 8:
        remaining = max_bytes - len(out)
        tail = decomp.flush(remaining + 1)
        out.extend(tail)
        if len(out) > max_bytes or not decomp.eof:
            raise UnsafeZipMemberError(
                f"Member {member_name!r} deflate stream incomplete or exceeded cap of {max_bytes} bytes"
            )
    elif method != 14 or (flags & 0x2):
        if not decomp.eof:
            raise CorruptZipError(f"Truncated compressed stream for member {member_name!r}")

    if len(out) != expected_uncomp:
        raise UnsafeZipMemberError(
            f"Member {member_name!r} decompressed to {len(out)} bytes, header declared {expected_uncomp} bytes"
        )
    return bytes(out)


def _write_verified_file(dest_path: Path, payload: bytes) -> Path:
    if dest_path.is_symlink():
        raise UnsafeZipMemberError(f"Refusing symlink destination: {dest_path}")
    for parent in dest_path.parents:
        if parent.exists() and parent.is_symlink():
            raise UnsafeZipMemberError(f"Refusing destination beneath symlink directory: {parent}")
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".a4b_fetch_", dir=str(dest_path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
        os.chmod(tmp_name, 0o644)
        if dest_path.is_symlink() or (dest_path.exists() and not stat.S_ISREG(dest_path.lstat().st_mode)):
            raise UnsafeZipMemberError(f"Refusing non-regular destination file: {dest_path}")
        os.replace(tmp_name, dest_path)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return dest_path


def fetch_remote_zip_member(
    url: str,
    member_name: str,
    *,
    dest_path: str | Path | None = None,
    expected_sha256: str | None = None,
    expected_bytes: int | None = None,
    expected_archive_bytes: int | None = None,
    max_member_bytes: int = MAX_REMOTE_ARCHIVE_MEMBER_BYTES,
    max_tail_bytes: int = DEFAULT_MAX_TAIL_BYTES,
    max_cd_bytes: int = DEFAULT_MAX_CD_BYTES,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    timeout: float = 30.0,
    allow_loopback_http: bool = False,
) -> tuple[bytes, RemoteZipFetchResult]:
    """Fetch and verify one member from a remote ZIP/ZIP64 archive using bounded HTTP Range requests."""
    validate_remote_url(url, allow_loopback_http=allow_loopback_http)
    validate_safe_relative_name(member_name, "requested member_name")
    if expected_sha256 is not None and not _SHA256_HEX_RE.fullmatch(expected_sha256):
        raise ValueError(f"expected_sha256 must be 64 lowercase hex characters, got {expected_sha256!r}")
    if expected_bytes is not None and (isinstance(expected_bytes, bool) or expected_bytes < 0):
        raise ValueError(f"expected_bytes must be >= 0, got {expected_bytes}")
    if expected_archive_bytes is not None and (
        isinstance(expected_archive_bytes, bool) or not isinstance(expected_archive_bytes, int) or expected_archive_bytes < 1
    ):
        raise ValueError(f"expected_archive_bytes must be >= 1, got {expected_archive_bytes}")
    if max_member_bytes <= 0 or max_tail_bytes < _EOCD_STRUCT.size or max_cd_bytes <= 0:
        raise ValueError("Byte caps must be positive")

    client = _HttpRangeClient(
        allow_loopback_http=allow_loopback_http,
        max_redirects=max_redirects,
        timeout=timeout,
    )
    total_size = client.probe_archive_size(url)
    if expected_archive_bytes is not None and total_size != expected_archive_bytes:
        raise ChecksumMismatchError(
            f"Remote archive byte size mismatch: expected {expected_archive_bytes}, server reported {total_size}"
        )
    if total_size < _EOCD_STRUCT.size:
        raise CorruptZipError(f"Remote file is too small ({total_size} bytes) to be a valid ZIP archive")

    # Probe small tail first so typical archives without huge comments transfer <= 4 KiB here.
    probe_len = min(total_size, DEFAULT_INITIAL_TAIL_BYTES, max_tail_bytes)
    tail_start = total_size - probe_len
    tail = client.get_range(url, tail_start, total_size - 1, max_bytes=max_tail_bytes)
    try:
        eocd_rel, eocd_fields = _find_eocd_offset(tail)
    except CorruptZipError:
        wider_len = min(total_size, max_tail_bytes)
        if wider_len <= probe_len:
            raise
        tail_start = total_size - wider_len
        tail = client.get_range(url, tail_start, total_size - 1, max_bytes=max_tail_bytes)
        eocd_rel, eocd_fields = _find_eocd_offset(tail)

    _, disk_num, cd_disk, disk_entries, total_entries, cd_size, cd_offset, _ = eocd_fields
    eocd_abs = tail_start + eocd_rel

    is_zip64 = (
        0xFFFF in (disk_num, cd_disk, disk_entries, total_entries)
        or 0xFFFFFFFF in (cd_size, cd_offset)
    )
    if eocd_abs >= _ZIP64_LOC_STRUCT.size:
        loc_abs = eocd_abs - _ZIP64_LOC_STRUCT.size
        if loc_abs >= tail_start:
            loc_bytes = tail[eocd_rel - _ZIP64_LOC_STRUCT.size : eocd_rel]
        else:
            loc_bytes = client.get_range(
                url, loc_abs, eocd_abs - 1, max_bytes=_ZIP64_LOC_STRUCT.size
            )
        if loc_bytes[:4] == _ZIP64_LOC_SIG:
            _, loc_disk, z64_eocd_abs, total_disks = _ZIP64_LOC_STRUCT.unpack(loc_bytes)
            if loc_disk != 0 or total_disks != 1:
                raise CorruptZipError("Multi-disk ZIP64 archives are unsupported")
            if z64_eocd_abs + _ZIP64_EOCD_STRUCT.size > loc_abs:
                raise CorruptZipError("Corrupt ZIP64 EOCD offset")
            if z64_eocd_abs >= tail_start and z64_eocd_abs + _ZIP64_EOCD_STRUCT.size <= tail_start + len(tail):
                rel = z64_eocd_abs - tail_start
                z64_bytes = tail[rel : rel + _ZIP64_EOCD_STRUCT.size]
            else:
                z64_bytes = client.get_range(
                    url,
                    z64_eocd_abs,
                    z64_eocd_abs + _ZIP64_EOCD_STRUCT.size - 1,
                    max_bytes=_ZIP64_EOCD_STRUCT.size,
                )
            z64 = _ZIP64_EOCD_STRUCT.unpack(z64_bytes)
            if z64[0] != _ZIP64_EOCD_SIG:
                raise CorruptZipError("Corrupt ZIP64 EOCD signature")
            disk_num, cd_disk = z64[4], z64[5]
            disk_entries, total_entries, cd_size, cd_offset = z64[6], z64[7], z64[8], z64[9]
            is_zip64 = False
    if is_zip64:
        raise CorruptZipError("ZIP64 sentinels set in EOCD without a valid ZIP64 EOCD locator")

    if disk_num != 0 or cd_disk != 0 or disk_entries != total_entries:
        raise CorruptZipError("Multi-disk ZIP archives are unsupported")
    if cd_size > max_cd_bytes:
        raise UnsafeZipMemberError(f"ZIP Central Directory size ({cd_size} bytes) exceeds cap of {max_cd_bytes} bytes")
    if cd_offset + cd_size > eocd_abs or cd_offset > total_size:
        raise CorruptZipError("ZIP Central Directory bounds fall outside archive")
    if total_entries == 0:
        if cd_size != 0:
            raise CorruptZipError("Empty ZIP reports non-zero Central Directory size")
        raise DataFetchError(f"Archive member {member_name!r} not found in remote ZIP")
    if cd_size == 0:
        raise CorruptZipError("Non-empty ZIP has zero Central Directory size")

    if cd_offset >= tail_start and cd_offset + cd_size <= tail_start + len(tail):
        cd_rel = cd_offset - tail_start
        cd_bytes = tail[cd_rel : cd_rel + cd_size]
    else:
        cd_bytes = client.get_range(url, cd_offset, cd_offset + cd_size - 1, max_bytes=max_cd_bytes)

    entries = _parse_cd_entries(cd_bytes, total_entries)
    matches = [entry for entry in entries if entry.filename == member_name]
    if not matches:
        raise DataFetchError(f"Archive member {member_name!r} not found in remote ZIP")
    if len(matches) > 1:
        raise CorruptZipError(f"Duplicate Central Directory entries for {member_name!r}")
    target = matches[0]

    validate_safe_relative_name(target.filename, "ZIP member")
    if (target.ext_attr >> 16) & 0o170000 == 0o120000:
        raise UnsafeZipMemberError(f"ZIP archive member is a symlink: {target.filename!r}")
    if target.flags & 0x1:
        raise UnsafeZipMemberError(f"Encrypted ZIP member is unsupported: {target.filename!r}")
    if target.uncomp_size > max_member_bytes or target.comp_size > max_member_bytes:
        raise UnsafeZipMemberError(
            f"ZIP member {target.filename!r} size (compressed={target.comp_size}, uncompressed={target.uncomp_size}) "
            f"exceeds cap of {max_member_bytes} bytes"
        )
    if expected_bytes is not None and target.uncomp_size != expected_bytes:
        raise ChecksumMismatchError(
            f"Member {target.filename!r} byte size mismatch: expected {expected_bytes}, archive declares {target.uncomp_size}"
        )

    lfh_offset = target.local_header_offset
    if lfh_offset + _LFH_STRUCT.size > cd_offset:
        raise CorruptZipError(f"Corrupt local header offset {lfh_offset} for {target.filename!r}")

    # Fetch Local File Header + compressed payload in one bounded Range request when extra field <= 256 bytes.
    max_fetch_cap = max_member_bytes + _LFH_STRUCT.size + 65535 + 65535
    guess_end = min(cd_offset - 1, lfh_offset + _LFH_STRUCT.size + len(target.raw_name) + 256 + target.comp_size - 1)
    lfh_and_body = client.get_range(url, lfh_offset, guess_end, max_bytes=max_fetch_cap)
    if len(lfh_and_body) < _LFH_STRUCT.size:
        raise CorruptZipError(f"Truncated Local File Header for {target.filename!r}")
    lfh = _LFH_STRUCT.unpack_from(lfh_and_body, 0)
    if lfh[0] != _LFH_SIG:
        raise CorruptZipError(f"Invalid Local File Header signature for {target.filename!r}")
    lfh_fname_len, lfh_extra_len = lfh[9], lfh[10]
    data_rel = _LFH_STRUCT.size + lfh_fname_len + lfh_extra_len
    need_end = data_rel + target.comp_size
    if lfh_offset + need_end > cd_offset:
        raise CorruptZipError(f"Member {target.filename!r} payload extends past Central Directory")
    if len(lfh_and_body) < need_end:
        more = client.get_range(
            url,
            lfh_offset + len(lfh_and_body),
            lfh_offset + need_end - 1,
            max_bytes=max_fetch_cap,
        )
        lfh_and_body = lfh_and_body + more

    comp_data = lfh_and_body[data_rel:need_end]
    payload = _decompress_bounded(
        comp_data,
        target.method,
        target.flags,
        target.uncomp_size,
        max_member_bytes,
        target.filename,
    )
    if (zlib.crc32(payload) & 0xFFFFFFFF) != target.crc32:
        raise CorruptZipError(f"CRC-32 mismatch for remote ZIP member {target.filename!r}")
    if expected_bytes is not None and len(payload) != expected_bytes:
        raise ChecksumMismatchError(
            f"Extracted byte size mismatch for {target.filename!r}: expected {expected_bytes}, got {len(payload)}"
        )

    actual_sha256 = hashlib.sha256(payload).hexdigest()
    if expected_sha256 is not None and actual_sha256 != expected_sha256:
        raise ChecksumMismatchError(
            f"SHA-256 mismatch for {target.filename!r}: expected {expected_sha256}, got {actual_sha256}"
        )

    written_path: str | None = None
    if dest_path is not None:
        written = _write_verified_file(Path(dest_path), payload)
        written_path = str(written)

    result = RemoteZipFetchResult(
        url=url,
        member_name=target.filename,
        sha256=actual_sha256,
        bytes=len(payload),
        compressed_bytes=target.comp_size,
        archive_bytes=total_size,
        bytes_downloaded=client.bytes_downloaded,
        range_requests=client.range_requests,
        dest_path=written_path,
    )
    return payload, result


def _sha256_regular_file(path: Path) -> tuple[str, int]:
    if path.is_symlink():
        raise UnsafeZipMemberError(f"Refusing symlink staged file: {path}")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeZipMemberError(f"Refusing non-regular staged file: {path}")
        h = hashlib.sha256()
        total = 0
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            total += len(chunk)
            h.update(chunk)
    return h.hexdigest(), total


def fetch_manifest_archive_members(
    dataset_dir: str | Path,
    input_dir: str | Path,
    *,
    local_name: str | None = None,
    max_member_bytes: int = MAX_REMOTE_ARCHIVE_MEMBER_BYTES,
    timeout: float = 30.0,
    allow_loopback_http: bool = False,
) -> list[dict[str, Any]]:
    """Fetch `remote_archive_member` sources declared in `<dataset_dir>/manifest.yaml` into `<input_dir>`."""
    import yaml

    ddir = Path(dataset_dir).resolve()
    in_dir = Path(input_dir)
    if in_dir.is_symlink():
        raise UnsafeZipMemberError(f"Refusing symlink input_dir: {in_dir}")
    manifest_path = ddir / "manifest.yaml"
    if not manifest_path.is_file():
        raise DataFetchError(f"Missing manifest.yaml in {ddir}")
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("sources"), list):
        raise DataFetchError(f"Malformed manifest.yaml in {ddir}")

    targets = [
        src
        for src in manifest["sources"]
        if isinstance(src, dict)
        and src.get("kind") == "remote_archive_member"
        and (local_name is None or src.get("local_name") == local_name)
    ]
    if local_name is not None and not targets:
        raise DataFetchError(f"No remote_archive_member source named {local_name!r} in {manifest_path}")
    if not targets:
        raise DataFetchError(f"No remote_archive_member sources declared in {manifest_path}")

    in_dir_resolved = in_dir.resolve()
    results: list[dict[str, Any]] = []
    for src in targets:
        lname = validate_safe_relative_name(src.get("local_name", ""), "local_name")
        dest = (in_dir_resolved / lname).resolve()
        if in_dir_resolved not in dest.parents and dest != in_dir_resolved:
            raise UnsafeZipMemberError(f"local_name escapes input_dir: {lname!r}")
        expected_sha = src.get("sha256")
        expected_bytes = src.get("bytes")
        expected_archive_bytes = src.get("archive_bytes")
        url = src.get("url")
        archive_member = src.get("archive_member")
        if not isinstance(url, str) or not isinstance(archive_member, str):
            raise DataFetchError(f"remote_archive_member source {lname!r} must declare url and archive_member")
        if expected_archive_bytes is not None and (
            isinstance(expected_archive_bytes, bool)
            or not isinstance(expected_archive_bytes, int)
            or expected_archive_bytes < 1
        ):
            raise DataFetchError(
                f"remote_archive_member {lname!r} declared invalid archive_bytes={expected_archive_bytes!r}"
            )
        if isinstance(expected_bytes, int) and expected_bytes > max_member_bytes:
            raise UnsafeZipMemberError(
                f"remote_archive_member {lname!r} declared bytes={expected_bytes} exceeds cap of {max_member_bytes}"
            )
        if dest.exists() or dest.is_symlink():
            actual_sha, actual_size = _sha256_regular_file(dest)
            if actual_sha != expected_sha or (expected_bytes is not None and actual_size != expected_bytes):
                raise ChecksumMismatchError(
                    f"Existing staged file {dest} does not match manifest pin (sha256={actual_sha}, bytes={actual_size})"
                )
            results.append(
                {
                    "status": "already_staged",
                    "local_name": lname,
                    "member_name": archive_member,
                    "sha256": actual_sha,
                    "bytes": actual_size,
                    "dest_path": str(dest),
                }
            )
            continue

        _, res = fetch_remote_zip_member(
            url,
            archive_member,
            dest_path=dest,
            expected_sha256=expected_sha,
            expected_bytes=expected_bytes,
            expected_archive_bytes=expected_archive_bytes,
            max_member_bytes=max_member_bytes,
            timeout=timeout,
            allow_loopback_http=allow_loopback_http,
        )
        row = res.to_dict()
        row["status"] = "fetched"
        row["local_name"] = lname
        results.append(row)
    return results
