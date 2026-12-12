"""KAN-118: bounded HTTP Range ZIP fetching, dataset staging, contributor sample sheets, and derived-file pinning."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import random
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import threading
import zipfile
import zlib

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_ROOT = REPO_ROOT / "examples"
DEMO_DS = EXAMPLES_ROOT / "datasets" / "GSE_DEMO_01"
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import checker, data_fetch  # noqa: E402
from a4b.checker import check_dataset_dir, load_dataset_docs, parse_dataset_to_tables  # noqa: E402
from a4b.cli import main as cli_main  # noqa: E402
from a4b.data_fetch import (  # noqa: E402
    ChecksumMismatchError,
    CorruptZipError,
    DataFetchError,
    InsecureSourceError,
    MAX_COMMITTED_SAMPLE_SHEET_BYTES,
    MAX_REMOTE_ARCHIVE_MEMBER_BYTES,
    MAX_STAGED_FILE_BYTES,
    RangeNotSupportedError,
    UnsafeZipMemberError,
    fetch_manifest_archive_members,
    fetch_remote_zip_member,
    validate_remote_url,
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@contextmanager
def _range_server(payload: bytes, *, mode: str = "range"):
    state: dict[str, object] = {"bytes_sent": 0, "requests": []}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_HEAD(self) -> None:
            with lock:
                state["requests"].append(("HEAD", self.path, self.headers.get("Range")))
            if mode == "no_head":
                self.send_response(405)
                self.end_headers()
                return
            if mode == "accept_ranges_none":
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Accept-Ranges", "none")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            if mode in ("range", "lying_extra"):
                self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        def do_GET(self) -> None:
            rng = self.headers.get("Range")
            with lock:
                state["requests"].append(("GET", self.path, rng))
            if mode == "accept_ranges_none":
                self.send_response(200)
                self.send_header("Accept-Ranges", "none")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                return
            if mode == "no_range_200" or not rng:
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                # Stream only a tiny prefix if caller closes early; ignore broken-pipe on early close.
                try:
                    self.wfile.write(payload[:1024])
                except BrokenPipeError:
                    pass
                return

            assert rng.startswith("bytes=")
            start_s, end_s = rng[len("bytes="):].split("-", 1)
            start = int(start_s)
            end = min(int(end_s), len(payload) - 1)
            if start < 0 or start > end or start >= len(payload):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(payload)}")
                self.end_headers()
                return

            chunk = payload[start : end + 1]
            if mode == "lying_extra":
                chunk = chunk + b"X" * 64
            self.send_response(206)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)
            with lock:
                state["bytes_sent"] = int(state["bytes_sent"]) + len(chunk)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()
    try:
        host, port = srv.server_address
        yield f"http://{host}:{port}/archive.zip", state
    finally:
        srv.shutdown()
        srv.server_close()
        thr.join(timeout=5)


def _build_multi_member_zip(target_name: str, target_bytes: bytes, padding_bytes: int = 2 * 1024 * 1024) -> bytes:
    """Create a synthetic multi-member ZIP with incompressible multi-MB padding + small target member."""
    rng = random.Random(118)
    pad = rng.randbytes(padding_bytes)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("raw/huge_unused_spectra.bin", pad, compress_type=zipfile.ZIP_STORED)
        zf.writestr(target_name, target_bytes, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("notes/readme.txt", b"extra trailing entry\n", compress_type=zipfile.ZIP_DEFLATED)
    return buf.getvalue()


def _build_zip64_archive(member_name: str, member_bytes: bytes) -> bytes:
    """Construct a valid single-member ZIP64 archive using 0xFFFFFFFF sentinels, ZIP64 extra field, and ZIP64 EOCD."""
    raw_name = member_name.encode("utf-8")
    comp_obj = zlib.compressobj(level=6, wbits=-zlib.MAX_WBITS)
    comp_bytes = comp_obj.compress(member_bytes) + comp_obj.flush()
    crc = zlib.crc32(member_bytes) & 0xFFFFFFFF

    lfh = struct.pack(
        "<4sHHHHHIIIHH",
        b"PK\x03\x04",
        45,
        0x800,
        8,
        0,
        0,
        crc,
        len(comp_bytes),
        len(member_bytes),
        len(raw_name),
        0,
    )
    local_part = lfh + raw_name + comp_bytes
    cd_offset = len(local_part)

    z64_extra = struct.pack("<HHQQQ", 0x0001, 24, len(member_bytes), len(comp_bytes), 0)
    cd = struct.pack(
        "<4sHHHHHHIIIHHHHHII",
        b"PK\x01\x02",
        (3 << 8) | 45,
        45,
        0x800,
        8,
        0,
        0,
        crc,
        0xFFFFFFFF,
        0xFFFFFFFF,
        len(raw_name),
        len(z64_extra),
        0,
        0,
        0,
        0o100644 << 16,
        0xFFFFFFFF,
    ) + raw_name + z64_extra
    cd_size = len(cd)
    z64_eocd_offset = cd_offset + cd_size

    z64_eocd = struct.pack(
        "<4sQHHIIQQQQ",
        b"PK\x06\x06",
        44,
        45,
        45,
        0,
        0,
        1,
        1,
        cd_size,
        cd_offset,
    )
    z64_loc = struct.pack("<4sIQI", b"PK\x06\x07", 0, z64_eocd_offset, 1)
    eocd = struct.pack(
        "<4sHHHHIIH",
        b"PK\x05\x06",
        0,
        0,
        0xFFFF,
        0xFFFF,
        0xFFFFFFFF,
        0xFFFFFFFF,
        0,
    )
    return local_part + cd + z64_eocd + z64_loc + eocd


def test_range_zip_fetch_downloads_only_tiny_member_under_5_percent(tmp_path: Path) -> None:
    target_payload = b"protein\tlog2fc\tpadj\nP1\t1.25\t0.001\nP2\t-0.80\t0.02\n"
    archive = _build_multi_member_zip("txt/proteinGroups.txt", target_payload, padding_bytes=2 * 1024 * 1024)
    expected_sha = _sha256(target_payload)
    out_file = tmp_path / "staging" / "proteinGroups.txt"

    with _range_server(archive, mode="range") as (url, state):
        # Single-member fetch cap (64 KiB) is far smaller than the 2 MiB archive!
        got_bytes, res = fetch_remote_zip_member(
            url,
            "txt/proteinGroups.txt",
            dest_path=out_file,
            expected_sha256=expected_sha,
            expected_bytes=len(target_payload),
            max_member_bytes=64 * 1024,
            allow_loopback_http=True,
        )

    assert got_bytes == target_payload
    assert out_file.read_bytes() == target_payload
    assert res.sha256 == expected_sha
    assert res.bytes == len(target_payload)
    assert res.archive_bytes == len(archive)
    assert res.bytes_downloaded < 0.05 * len(archive)
    assert int(state["bytes_sent"]) < 0.05 * len(archive)
    assert any(method == "GET" and rng is not None for method, _, rng in state["requests"])


def test_range_zip_fetch_supports_zip64_and_no_head_servers(tmp_path: Path) -> None:
    payload = b"gene\tsample_a\tsample_b\nAtf4\t10\t20\n"
    z64 = _build_zip64_archive("data/counts.tsv", payload)
    out = tmp_path / "counts.tsv"
    with _range_server(z64, mode="no_head") as (url, state):
        got, res = fetch_remote_zip_member(
            url,
            "data/counts.tsv",
            dest_path=out,
            expected_sha256=_sha256(payload),
            allow_loopback_http=True,
        )
    assert got == payload
    assert out.read_bytes() == payload
    assert res.sha256 == _sha256(payload)
    assert any(r[2] == "bytes=0-0" for r in state["requests"])


def test_range_zip_fetch_security_and_failure_modes(tmp_path: Path) -> None:
    payload = b"hello\tworld\n"
    archive = _build_multi_member_zip("ok/member.tsv", payload, padding_bytes=32 * 1024)

    # 1. Refuses insecure http:// scheme by default and for non-loopback even if flag set
    with pytest.raises(InsecureSourceError, match="http://"):
        fetch_remote_zip_member("http://example.org/archive.zip", "ok/member.tsv")
    with pytest.raises(InsecureSourceError, match="http://"):
        fetch_remote_zip_member("http://example.org/archive.zip", "ok/member.tsv", allow_loopback_http=True)

    with _range_server(archive, mode="range") as (url, _):
        with pytest.raises(InsecureSourceError, match="http://"):
            fetch_remote_zip_member(url, "ok/member.tsv", allow_loopback_http=False)

        # 2. Refuses SHA-256 mismatch and does not write dest_path
        bad_dest = tmp_path / "should_not_exist.tsv"
        with pytest.raises(ChecksumMismatchError, match="SHA-256 mismatch"):
            fetch_remote_zip_member(
                url,
                "ok/member.tsv",
                dest_path=bad_dest,
                expected_sha256="0" * 64,
                allow_loopback_http=True,
            )
        assert not bad_dest.exists()

        # 3. Refuses path traversal in requested name
        with pytest.raises(UnsafeZipMemberError, match="path traversal"):
            fetch_remote_zip_member(url, "../evil.tsv", allow_loopback_http=True)
        with pytest.raises(UnsafeZipMemberError, match="leading '/'"):
            fetch_remote_zip_member(url, "/etc/passwd", allow_loopback_http=True)

        # 4. Fails loudly when member missing
        with pytest.raises(DataFetchError, match="not found"):
            fetch_remote_zip_member(url, "missing.tsv", allow_loopback_http=True)

        # 5. Refuses symlink destination
        sym_target = tmp_path / "real.tsv"
        sym_target.write_text("existing\n", encoding="utf-8")
        sym_dest = tmp_path / "link.tsv"
        sym_dest.symlink_to(sym_target)
        with pytest.raises(UnsafeZipMemberError, match="Refusing symlink destination"):
            fetch_remote_zip_member(url, "ok/member.tsv", dest_path=sym_dest, allow_loopback_http=True)

    # 6. Refuses non-Range 200 OK server & Accept-Ranges: none
    with _range_server(archive, mode="no_range_200") as (url_200, _):
        with pytest.raises(RangeNotSupportedError, match="206"):
            fetch_remote_zip_member(url_200, "ok/member.tsv", allow_loopback_http=True)
    with _range_server(archive, mode="accept_ranges_none") as (url_none, _):
        with pytest.raises(RangeNotSupportedError, match="Accept-Ranges: none"):
            fetch_remote_zip_member(url_none, "ok/member.tsv", allow_loopback_http=True)
    with _range_server(archive, mode="lying_extra") as (url_lie, _):
        with pytest.raises(UnsafeZipMemberError, match="more bytes"):
            fetch_remote_zip_member(url_lie, "ok/member.tsv", allow_loopback_http=True)

    # 7. Refuses corrupt EOCD
    with _range_server(b"not a zip archive at all" * 20, mode="range") as (url_bad, _):
        with pytest.raises(CorruptZipError, match="End of Central Directory"):
            fetch_remote_zip_member(url_bad, "ok/member.tsv", allow_loopback_http=True)

    # 8. Refuses symlink entry & zip-slip entry inside ZIP Central Directory
    buf_sym = io.BytesIO()
    with zipfile.ZipFile(buf_sym, "w") as zf:
        zi = zipfile.ZipInfo("link_member")
        zi.create_system = 3
        zi.external_attr = (0o120777 << 16)
        zf.writestr(zi, b"/etc/passwd")
        zi_slip = zipfile.ZipInfo("../escape.txt")
        zf.writestr(zi_slip, b"bad")
    with _range_server(buf_sym.getvalue(), mode="range") as (url_sym, _):
        with pytest.raises(UnsafeZipMemberError, match="symlink"):
            fetch_remote_zip_member(url_sym, "link_member", allow_loopback_http=True)

    # 9. Refuses zip-bomb exceeding max_member_bytes
    bomb_payload = b"A" * (128 * 1024)
    bomb_zip = _build_multi_member_zip("bomb.txt", bomb_payload, padding_bytes=1024)
    with _range_server(bomb_zip, mode="range") as (url_bomb, _):
        with pytest.raises(UnsafeZipMemberError, match="exceeds cap"):
            fetch_remote_zip_member(url_bomb, "bomb.txt", max_member_bytes=16 * 1024, allow_loopback_http=True)


def _setup_kan118_mini_root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir(parents=True, exist_ok=True)
    for shared in ("registry", "schema", "concepts", "signatures"):
        (root / shared).symlink_to((EXAMPLES_ROOT / shared).resolve())
    return root


def test_contributor_sample_sheet_and_input_dir_staging(tmp_path: Path) -> None:
    root = _setup_kan118_mini_root(tmp_path)
    ds = root / "datasets" / "GSE_DEMO_01"
    shutil.copytree(DEMO_DS, ds, ignore=shutil.ignore_patterns("fixtures"))

    # Contributor authors sample_sheet.tsv directly inside datasets/<ID>/ (committed, reviewed like code)
    committed_sheet = ds / "sample_sheet.tsv"
    shutil.copyfile(DEMO_DS / "fixtures" / "sample_sheet.tsv", committed_sheet)
    sheet_bytes = committed_sheet.read_bytes()

    # Large raw counts table lives ONLY in external staging dir passed via --input-dir
    staging = tmp_path / "staging_input"
    staging.mkdir()
    staged_counts = staging / "raw_counts.tsv"
    shutil.copyfile(DEMO_DS / "fixtures" / "raw_counts.tsv", staged_counts)
    counts_bytes = staged_counts.read_bytes()

    man = yaml.safe_load((ds / "manifest.yaml").read_text(encoding="utf-8"))
    man["sources"] = [
        {
            "kind": "contributor_sample_sheet",
            "url": None,
            "local_name": "sample_sheet.tsv",
            "sha256": _sha256(sheet_bytes),
            "bytes": len(sheet_bytes),
        },
        {
            "kind": "remote_file",
            "url": "https://example.org/GSE_DEMO_01/raw_counts.tsv",
            "local_name": "raw_counts.tsv",
            "sha256": _sha256(counts_bytes),
            "bytes": len(counts_bytes),
        },
    ]
    (ds / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")

    # Static check without --input-dir verifies committed sample_sheet.tsv while marking remote raw_counts.tsv not_run
    res_static, _ = check_dataset_dir(ds, repo_root=root, static_only=True)
    assert res_static.passed, res_static.hard_errors
    assert any("source_sha256[raw_counts.tsv]" in nr for nr in res_static.not_run)
    assert not any("sample_sheet.tsv" in nr for nr in res_static.not_run)

    # Executed check & Step 1 parse with --input-dir staging succeed without mutating staging
    res_exec, tables = check_dataset_dir(ds, input_dir=staging, repo_root=root, execute_untrusted=True)
    assert res_exec.passed, res_exec.hard_errors
    assert tables is not None
    assert not (staging / "sample_sheet.tsv").exists()

    rec = parse_dataset_to_tables(ds, tmp_path / "tables", input_dir=staging, repo_root=root, execute_untrusted=True)
    assert rec["dataset_id"] == "GSE_DEMO_01"

    # Negative: same-length tampered content triggers SHA256 mismatch, different length triggers byte mismatch
    committed_sheet.write_bytes(b"X" + sheet_bytes[1:])
    res_tamper_sha, _ = check_dataset_dir(ds, repo_root=root, static_only=True)
    assert not res_tamper_sha.passed
    assert any("SHA256 mismatch on sample_sheet.tsv" in e for e in res_tamper_sha.hard_errors)

    committed_sheet.write_text("tampered\n", encoding="utf-8")
    res_tamper_len, _ = check_dataset_dir(ds, repo_root=root, static_only=True)
    assert not res_tamper_len.passed
    assert any("Byte size mismatch on sample_sheet.tsv" in e for e in res_tamper_len.hard_errors)

    committed_sheet.unlink()
    outside = tmp_path / "outside.tsv"
    outside.write_bytes(sheet_bytes)
    committed_sheet.symlink_to(outside)
    res_sym, _ = check_dataset_dir(ds, repo_root=root, static_only=True)
    assert not res_sym.passed
    assert any("symlink" in e.lower() for e in res_sym.hard_errors)

    committed_sheet.unlink()
    res_missing, _ = check_dataset_dir(ds, repo_root=root, static_only=True)
    assert not res_missing.passed
    assert any("Missing committed contributor_sample_sheet" in e for e in res_missing.hard_errors)


def test_derived_file_provenance_and_size_policy_tiers(tmp_path: Path) -> None:
    root = _setup_kan118_mini_root(tmp_path)
    ds = root / "datasets" / "GSE_DEMO_01"
    shutil.copytree(DEMO_DS, ds, ignore=shutil.ignore_patterns("fixtures"))

    committed_sheet = ds / "sample_sheet.tsv"
    shutil.copyfile(DEMO_DS / "fixtures" / "sample_sheet.tsv", committed_sheet)
    sheet_bytes = committed_sheet.read_bytes()

    # Committed deterministic conversion script
    derive_script = ds / "derive.py"
    derive_script.write_text(
        "import sys\nfrom pathlib import Path\nPath(sys.argv[2]).write_bytes(Path(sys.argv[1]).read_bytes())\n",
        encoding="utf-8",
    )
    script_sha = _sha256(derive_script.read_bytes())

    # Remote archive containing original counts
    orig_counts = (DEMO_DS / "fixtures" / "raw_counts.tsv").read_bytes()
    orig_sha = _sha256(orig_counts)
    archive = _build_multi_member_zip("bundle/orig_counts.tsv", orig_counts, padding_bytes=128 * 1024)

    staging = tmp_path / "staging"
    staging.mkdir()

    man = yaml.safe_load((ds / "manifest.yaml").read_text(encoding="utf-8"))
    with _range_server(archive, mode="range") as (url, _):
        man["sources"] = [
            {
                "kind": "contributor_sample_sheet",
                "url": None,
                "local_name": "sample_sheet.tsv",
                "sha256": _sha256(sheet_bytes),
                "bytes": len(sheet_bytes),
            },
            {
                "kind": "remote_archive_member",
                "url": url,
                "archive_member": "bundle/orig_counts.tsv",
                "local_name": "orig_counts.tsv",
                "sha256": orig_sha,
                "bytes": len(orig_counts),
            },
            {
                "kind": "derived",
                "url": None,
                "local_name": "raw_counts.tsv",
                "sha256": orig_sha,
                "bytes": len(orig_counts),
                "derived_from": [{"local_name": "orig_counts.tsv", "sha256": orig_sha}],
                "derived_script": "derive.py",
                "derived_script_sha256": script_sha,
                "derived_command": "python3 derive.py orig_counts.tsv raw_counts.tsv",
            },
        ]
        (ds / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")

        # Note: use explicit allow_loopback_http=True because local test server uses loopback http://
        fetched = fetch_manifest_archive_members(ds, staging, allow_loopback_http=True)
        assert fetched[0]["status"] == "fetched"
        # Second call reuses already-staged verified file
        cached = fetch_manifest_archive_members(ds, staging, allow_loopback_http=True)
        assert cached[0]["status"] == "already_staged"

    # Simulate running the committed deterministic derivation command into staging
    (staging / "raw_counts.tsv").write_bytes((staging / "orig_counts.tsv").read_bytes())

    # Replace remote_archive_member url with https:// for manifest validation (checker enforces https://)
    man["sources"][1]["url"] = "https://example.org/bundle.zip"
    (ds / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")

    res_ok, _ = check_dataset_dir(ds, input_dir=staging, repo_root=root, execute_untrusted=True)
    assert res_ok.passed, res_ok.hard_errors

    # Tampered derived_script fails loudly even in static_only mode
    derive_script.write_text("# modified\n", encoding="utf-8")
    res_bad_script, _ = check_dataset_dir(ds, repo_root=root, static_only=True)
    assert not res_bad_script.passed
    assert any("SHA256 mismatch on derived_script derive.py" in e for e in res_bad_script.hard_errors)

    # Negative manifest checks: opaque derivation, bad derived_from hash, local abs path, size tier caps
    base_man_text = (ds / "manifest.yaml").read_text(encoding="utf-8")
    bad_cases: list[tuple[object, str]] = [
        # Missing derived_command / opaque local derivation
        (lambda m: m["sources"][2].pop("derived_command"), "derived_command"),
        # derived_from points to undeclared file
        (
            lambda m: m["sources"][2].__setitem__("derived_from", [{"local_name": "secret.xlsx", "sha256": orig_sha}]),
            "undeclared source",
        ),
        # derived_from hash mismatch against pinned source
        (
            lambda m: m["sources"][2].__setitem__("derived_from", [{"local_name": "orig_counts.tsv", "sha256": "f" * 64}]),
            "!= pinned source sha256",
        ),
        # Local home path in derived_command
        (
            lambda m: m["sources"][2].__setitem__(
                "derived_command", "python3 derive.py " + "/" + "home/your_user/in.tsv raw_counts.tsv"
            ),
            "absolute paths",
        ),
        # Oversized contributor sample sheet tier (> 1 MiB)
        (lambda m: m["sources"][0].__setitem__("bytes", MAX_COMMITTED_SAMPLE_SHEET_BYTES + 1), "exceeds committed cap"),
        # Oversized remote archive member tier (> 512 MiB)
        (
            lambda m: m["sources"][1].__setitem__("bytes", MAX_REMOTE_ARCHIVE_MEMBER_BYTES + 1),
            "exceeds remote archive member cap",
        ),
        # Oversized staged derived/remote_file tier (> 2 GiB)
        (lambda m: m["sources"][2].__setitem__("bytes", MAX_STAGED_FILE_BYTES + 1), "exceeds staged file cap"),
    ]
    try:
        for mutate, expected_err in bad_cases:
            m_copy = yaml.safe_load(base_man_text)
            mutate(m_copy)
            (ds / "manifest.yaml").write_text(yaml.safe_dump(m_copy, sort_keys=False), encoding="utf-8")
            _, _, doc_errs = load_dataset_docs(ds, root)
            assert any(expected_err in err for err in doc_errs), (
                f"Expected error matching {expected_err!r}, got {doc_errs}"
            )
    finally:
        (ds / "manifest.yaml").write_text(base_man_text, encoding="utf-8")


def test_cli_fetch_dataset_member_dispatch_without_modifying_cli_py(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = b"id\tval\nG1\t42\n"
    archive = _build_multi_member_zip("dir/table.tsv", payload, padding_bytes=128 * 1024)
    expected_sha = _sha256(payload)
    out_file = tmp_path / "out" / "table.tsv"

    # Insecure http:// URL on CLI is refused with exit code 1
    rc_bad = cli_main(
        [
            "fetch-dataset-member",
            "--url",
            "http://example.org/archive.zip",
            "--member",
            "dir/table.tsv",
            "--out",
            str(out_file),
        ]
    )
    assert rc_bad == 1
    assert "http://" in capsys.readouterr().err

    # Missing required args returns exit code 2
    assert cli_main(["fetch-dataset-member"]) == 2
    capsys.readouterr()

    # Dispatch through a4b.cli.main into _cli/datasets.py works end-to-end against Range server
    orig_fetch = data_fetch.fetch_remote_zip_member
    with _range_server(archive, mode="range") as (url, _):
        monkeypatch.setattr(
            data_fetch,
            "fetch_remote_zip_member",
            lambda *a, **kw: orig_fetch(*a, **{**kw, "allow_loopback_http": True}),
        )
        rc_ok = cli_main(
            [
                "fetch-dataset-member",
                "--url",
                url,
                "--member",
                "dir/table.tsv",
                "--out",
                str(out_file),
                "--sha256",
                expected_sha,
                "--expected-bytes",
                str(len(payload)),
                "--json",
            ]
        )
    assert rc_ok == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["sha256"] == expected_sha
    assert parsed["bytes_downloaded"] < 0.05 * len(archive)
    assert out_file.read_bytes() == payload

    # Plain mode (without --json) emits human-readable summary rather than JSON
    out_plain = tmp_path / "out" / "table_plain.tsv"
    with _range_server(archive, mode="range") as (url, _):
        monkeypatch.setattr(
            data_fetch,
            "fetch_remote_zip_member",
            lambda *a, **kw: orig_fetch(*a, **{**kw, "allow_loopback_http": True}),
        )
        rc_plain = cli_main(
            [
                "fetch-dataset-member",
                "--url",
                url,
                "--member",
                "dir/table.tsv",
                "--out",
                str(out_plain),
            ]
        )
    assert rc_plain == 0
    plain_stdout = capsys.readouterr().out
    assert plain_stdout.startswith("fetched: dir/table.tsv")
    with pytest.raises(json.JSONDecodeError):
        json.loads(plain_stdout)

    # Mixing manifest-mode flags with direct-mode flags is refused (exit code 2)
    rc_mix = cli_main(
        [
            "fetch-dataset-member",
            "--dataset-dir",
            str(tmp_path),
            "--input-dir",
            str(tmp_path),
            "--url",
            "https://example.org/archive.zip",
            "--member",
            "dir/table.tsv",
            "--out",
            str(out_file),
        ]
    )
    assert rc_mix == 2
    assert "cannot be combined" in capsys.readouterr().err

    # Exceeding MAX_REMOTE_ARCHIVE_MEMBER_BYTES on --max-bytes is refused (exit code 2)
    rc_cap = cli_main(
        [
            "fetch-dataset-member",
            "--url",
            "https://example.org/archive.zip",
            "--member",
            "dir/table.tsv",
            "--out",
            str(out_file),
            "--max-bytes",
            str(MAX_REMOTE_ARCHIVE_MEMBER_BYTES + 1),
        ]
    )
    assert rc_cap == 2
    assert "--max-bytes" in capsys.readouterr().err


@contextmanager
def _custom_http_server(handler_cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()
    try:
        host, port = srv.server_address
        yield f"http://{host}:{port}"
    finally:
        srv.shutdown()
        srv.server_close()
        thr.join(timeout=5)


def test_b1_redirect_counter_scoped_per_request() -> None:
    """Single-hop 302 redirects across >=4 Range requests succeed under default max_redirects=3 (B1)."""
    payload = b"col1\tcol2\n1\t2\n"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("pad.bin", b"P" * (128 * 1024), compress_type=zipfile.ZIP_STORED)
        zf.writestr("target/data.tsv", payload, compress_type=zipfile.ZIP_DEFLATED)
        for idx in range(120):
            zf.writestr(f"extra/member_{idx:03d}.txt", b"x", compress_type=zipfile.ZIP_STORED)
    archive = buf.getvalue()

    class RedirHandler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            return

        def do_HEAD(self) -> None:
            if self.path == "/redir.zip":
                self.send_response(302)
                self.send_header("Location", "/archive.zip")
                self.end_headers()
                return
            if self.path == "/hop1.zip":
                self.send_response(302)
                self.send_header("Location", "/hop2.zip")
                self.end_headers()
                return
            if self.path == "/hop2.zip":
                self.send_response(302)
                self.send_header("Location", "/archive.zip")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(archive)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        def do_GET(self) -> None:
            if self.path == "/redir.zip":
                self.send_response(302)
                self.send_header("Location", "/archive.zip")
                self.end_headers()
                return
            rng = self.headers.get("Range")
            assert rng and rng.startswith("bytes=")
            start_s, end_s = rng[len("bytes="):].split("-", 1)
            start = int(start_s)
            end = min(int(end_s), len(archive) - 1)
            chunk = archive[start : end + 1]
            self.send_response(206)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(archive)}")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)

    with _custom_http_server(RedirHandler) as base:
        got, res = fetch_remote_zip_member(
            f"{base}/redir.zip",
            "target/data.tsv",
            expected_sha256=_sha256(payload),
            max_redirects=1,
            allow_loopback_http=True,
        )
        assert got == payload
        assert res.range_requests >= 3

        with pytest.raises(DataFetchError, match="Exceeded max redirects"):
            fetch_remote_zip_member(
                f"{base}/hop1.zip",
                "target/data.tsv",
                max_redirects=1,
                allow_loopback_http=True,
            )


def test_b2_probe_archive_size_does_not_swallow_head_security_or_redirect_errors() -> None:
    """HEAD SSRF redirects, non-http redirects, and 404/redirect-limit errors never fall back to GET (B2)."""
    archive = _build_multi_member_zip("ok.txt", b"hello\n", padding_bytes=1024)
    get_hits: list[str] = []

    class HeadProbeHandler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            return

        def do_HEAD(self) -> None:
            if self.path == "/head_private":
                self.send_response(302)
                self.send_header("Location", "http://10.0.0.1/secret.zip")
                self.end_headers()
            elif self.path == "/head_file":
                self.send_response(302)
                self.send_header("Location", "file:///etc/passwd")
                self.end_headers()
            elif self.path == "/head_404":
                self.send_response(404)
                self.end_headers()
            elif self.path == "/head_501":
                self.send_response(501)
                self.end_headers()

        def do_GET(self) -> None:
            get_hits.append(self.path)
            rng = self.headers.get("Range")
            assert rng and rng.startswith("bytes=")
            start_s, end_s = rng[len("bytes="):].split("-", 1)
            start = int(start_s)
            end = min(int(end_s), len(archive) - 1)
            chunk = archive[start : end + 1]
            self.send_response(206)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(archive)}")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)

    with _custom_http_server(HeadProbeHandler) as base:
        with pytest.raises(InsecureSourceError):
            fetch_remote_zip_member(f"{base}/head_private", "ok.txt", allow_loopback_http=True)
        with pytest.raises(InsecureSourceError):
            fetch_remote_zip_member(f"{base}/head_file", "ok.txt", allow_loopback_http=True)
        with pytest.raises(DataFetchError, match="HTTP 404"):
            fetch_remote_zip_member(f"{base}/head_404", "ok.txt", allow_loopback_http=True)
        assert get_hits == []

        # HEAD 501 still legitimately falls back to GET Range: bytes=0-0
        got, _ = fetch_remote_zip_member(f"{base}/head_501", "ok.txt", allow_loopback_http=True)
        assert got == b"hello\n"
        assert get_hits


def test_b3_validate_remote_url_and_dns_pinning(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse localhost, non-canonical IPv4 literals, private DNS resolutions, and DNS failures (B3)."""
    bad_urls = [
        "https://localhost/a.zip",
        "https://localhost./a.zip",
        "https://sub.localhost/a.zip",
        "https://127.0.0.1/a.zip",
        "https://[::1]/a.zip",
        "https://[::ffff:127.0.0.1]/a.zip",
        "https://0.0.0.0/a.zip",
        "https://2130706433/a.zip",
        "https://0x7f000001/a.zip",
        "https://0177.0.0.1/a.zip",
        "https://127.1/a.zip",
    ]
    for bad in bad_urls:
        with pytest.raises(InsecureSourceError):
            validate_remote_url(bad, allow_loopback_http=False)

    for bad_even_with_flag in (
        "http://2130706433/a.zip",
        "http://0x7f000001/a.zip",
        "http://0.0.0.0/a.zip",
    ):
        with pytest.raises(InsecureSourceError):
            validate_remote_url(bad_even_with_flag, allow_loopback_http=True)

    # DNS resolution returning private / loopback / metadata / CGNAT IPs is refused before connecting
    for resolved_ip in ("127.0.0.1", "10.0.0.5", "169.254.169.254", "100.64.0.1", "::1", "fe80::1"):
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, *_a, _ip=resolved_ip, **_kw: [
                (socket.AF_INET6 if ":" in _ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (_ip, port))
            ],
        )
        with pytest.raises(InsecureSourceError, match="disallowed IP"):
            fetch_remote_zip_member("https://data.example.org/a.zip", "a.txt")

    # DNS resolution failure fails loudly with DataFetchError (never silently skipped)
    def _fail_dns(*_args: object, **_kwargs: object):
        raise socket.gaierror(8, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", _fail_dns)
    with pytest.raises(DataFetchError, match="DNS resolution failed"):
        fetch_remote_zip_member("https://nonexistent.example.org/a.zip", "a.txt")


def test_f1_f2_f3_lzma_empty_zip_and_archive_bytes(tmp_path: Path) -> None:
    """Verify ZIP_LZMA extraction (F1), empty ZIP handling (F2), and manifest archive_bytes pinning (F3)."""
    # F1: ZIP_LZMA (method 14) non-empty + 0-byte extraction and zip-bomb cap
    lz_payload = b"lzma-row-1\tlzma-row-2\n" * 16
    lz_buf = io.BytesIO()
    with zipfile.ZipFile(lz_buf, "w") as zf:
        zf.writestr("pad.bin", b"Q" * (64 * 1024), compress_type=zipfile.ZIP_STORED)
        zf.writestr("m.tsv", lz_payload, compress_type=zipfile.ZIP_LZMA)
        zf.writestr("empty.tsv", b"", compress_type=zipfile.ZIP_LZMA)
    lz_archive = lz_buf.getvalue()

    with _range_server(lz_archive, mode="range") as (url, _):
        got_lz, _ = fetch_remote_zip_member(
            url, "m.tsv", expected_sha256=_sha256(lz_payload), allow_loopback_http=True
        )
        assert got_lz == lz_payload
        got_empty, _ = fetch_remote_zip_member(
            url, "empty.tsv", expected_bytes=0, allow_loopback_http=True
        )
        assert got_empty == b""
        with pytest.raises(UnsafeZipMemberError, match="exceeds cap"):
            fetch_remote_zip_member(url, "m.tsv", max_member_bytes=64, allow_loopback_http=True)

    # F2: Empty ZIP (total_entries == 0, cd_size == 0), including with >4 KiB EOCD comment
    empty_buf = io.BytesIO()
    with zipfile.ZipFile(empty_buf, "w") as zf:
        zf.comment = b"C" * 8192
    with _range_server(empty_buf.getvalue(), mode="range") as (url_empty, _):
        with pytest.raises(DataFetchError, match="not found"):
            fetch_remote_zip_member(url_empty, "missing.tsv", allow_loopback_http=True)

    # F3: fetch_manifest_archive_members verifies archive_bytes when pinned in manifest.yaml
    ds = tmp_path / "ds"
    ds.mkdir()
    staging = tmp_path / "staging"
    staging.mkdir()
    with _range_server(lz_archive, mode="range") as (url, _):
        manifest = {
            "sources": [
                {
                    "kind": "remote_archive_member",
                    "url": url,
                    "archive_member": "m.tsv",
                    "archive_bytes": len(lz_archive) + 123,
                    "local_name": "m.tsv",
                    "sha256": _sha256(lz_payload),
                    "bytes": len(lz_payload),
                }
            ]
        }
        (ds / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
        with pytest.raises(ChecksumMismatchError, match="Remote archive byte size mismatch"):
            fetch_manifest_archive_members(ds, staging, allow_loopback_http=True)
        assert not (staging / "m.tsv").exists()

        manifest["sources"][0]["archive_bytes"] = len(lz_archive)
        (ds / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
        rows = fetch_manifest_archive_members(ds, staging, allow_loopback_http=True)
        assert rows[0]["status"] == "fetched"
        assert rows[0]["archive_bytes"] == len(lz_archive)
        assert (staging / "m.tsv").read_bytes() == lz_payload


def test_f5_legacy_manifest_without_kind_validates_url(tmp_path: Path) -> None:
    """Legacy manifests omitting `kind` allow informational ftp:// links while rejecting unsafe/local URLs and fetched ftp://."""
    root = _setup_kan118_mini_root(tmp_path)
    ds = root / "datasets" / "GSE_DEMO_01"
    shutil.copytree(DEMO_DS, ds)

    man = yaml.safe_load((ds / "manifest.yaml").read_text(encoding="utf-8"))
    for bad_url in (
        "http://example.org/sample_sheet.tsv",
        "file:///etc/passwd",
        "https://localhost/sample_sheet.tsv",
        "ftp://localhost/sample_sheet.tsv",
        "ftp://127.0.0.1/sample_sheet.tsv",
        "ftp://" + "user:pw@" + "ftp.ncbi.nlm.nih.gov/sample_sheet.tsv",
    ):
        m_bad = yaml.safe_load(yaml.safe_dump(man))
        m_bad["sources"][0]["url"] = bad_url
        (ds / "manifest.yaml").write_text(yaml.safe_dump(m_bad, sort_keys=False), encoding="utf-8")
        _, _, doc_errs = load_dataset_docs(ds, root)
        assert doc_errs, f"Expected URL validation error for legacy manifest url={bad_url!r}"

    # Legacy informational ftp:// GEO URL (without kind) and url: null remain valid
    for ok_url in (
        "ftp://ftp.ncbi.nlm.nih.gov/geo/series/GSE229nnn/GSE229552/suppl/GSE229552_NSC_bulk_transcriptome.xlsx",
        None,
    ):
        m_ok = yaml.safe_load(yaml.safe_dump(man))
        m_ok["sources"][0]["url"] = ok_url
        (ds / "manifest.yaml").write_text(yaml.safe_dump(m_ok, sort_keys=False), encoding="utf-8")
        _, _, ok_errs = load_dataset_docs(ds, root)
        assert ok_errs == [], f"Unexpected errors for legacy url={ok_url!r}: {ok_errs}"

    # Explicit fetched remote kinds and direct fetcher must still refuse ftp://
    for fetched_kind in ("remote_file", "remote_archive_member"):
        m_ftp = yaml.safe_load(yaml.safe_dump(man))
        m_ftp["sources"][0]["kind"] = fetched_kind
        m_ftp["sources"][0]["url"] = "ftp://ftp.ncbi.nlm.nih.gov/geo/series/GSE1nnn/GSE1/suppl/archive.zip"
        if fetched_kind == "remote_archive_member":
            m_ftp["sources"][0]["archive_member"] = "sample_sheet.tsv"
        (ds / "manifest.yaml").write_text(yaml.safe_dump(m_ftp, sort_keys=False), encoding="utf-8")
        _, _, ftp_errs = load_dataset_docs(ds, root)
        assert ftp_errs, f"Expected ftp:// refusal for kind={fetched_kind!r}"

    with pytest.raises(InsecureSourceError, match="https://"):
        fetch_remote_zip_member("ftp://ftp.ncbi.nlm.nih.gov/geo/archive.zip", "sample_sheet.tsv")

    staging = tmp_path / "staging_ftp"
    staging.mkdir()
    with pytest.raises(InsecureSourceError, match="https://"):
        fetch_manifest_archive_members(ds, staging)


def test_tls_certificate_validation_and_user_agent_on_wire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify HTTPS TLS wrapping, hostname/CA checks, and generic User-Agent across HEAD/GET/redirects."""
    payload = b"id\tval\nG1\t42\n"
    archive = _build_multi_member_zip("t.tsv", payload, padding_bytes=16 * 1024)
    cert_dir = tmp_path / "certs"
    cert_dir.mkdir()

    def ossl(*args: str) -> None:
        subprocess.run(["openssl", *args], cwd=cert_dir, check=True, capture_output=True)

    def make_ca(tag: str) -> None:
        ossl(
            "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", f"{tag}.key", "-out", f"{tag}.pem", "-days", "2", "-subj", f"/CN={tag}",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        )

    def make_leaf(tag: str, ca: str, san: str) -> None:
        (cert_dir / f"{tag}.ext").write_text(
            f"subjectAltName={san}\nbasicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\n"
            "extendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n",
            encoding="utf-8",
        )
        ossl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{tag}.key", "-out", f"{tag}.csr", "-subj", f"/CN={tag}")
        ossl(
            "x509", "-req", "-in", f"{tag}.csr", "-CA", f"{ca}.pem", "-CAkey", f"{ca}.key",
            "-CAcreateserial", "-out", f"{tag}.pem", "-days", "2", "-extfile", f"{tag}.ext",
        )

    make_ca("ca1")
    make_ca("ca2")
    make_leaf("good", "ca1", "DNS:localhost")
    make_leaf("wrongname", "ca1", "DNS:wrong.example")

    @contextmanager
    def _tls_server(leaf: str):
        req_log: list[tuple[str, str, dict[str, str]]] = []

        class TlsHandler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return

            def do_HEAD(self) -> None:
                req_log.append(("HEAD", self.path, dict(self.headers.items())))
                if self.path == "/redir.zip":
                    self.send_response(302)
                    self.send_header("Location", "/a.zip")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(archive)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

            def do_GET(self) -> None:
                req_log.append(("GET", self.path, dict(self.headers.items())))
                rng = self.headers["Range"][len("bytes="):]
                s_str, e_str = rng.split("-", 1)
                s, e = int(s_str), min(int(e_str), len(archive) - 1)
                body = archive[s : e + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {s}-{e}/{len(archive)}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert_dir / f"{leaf}.pem", cert_dir / f"{leaf}.key")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), TlsHandler)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        thr = threading.Thread(target=srv.serve_forever, daemon=True)
        thr.start()
        try:
            yield srv.server_address[1], req_log
        finally:
            srv.shutdown()
            srv.server_close()
            thr.join(timeout=5)

    assert data_fetch.USER_AGENT == "Python-urllib/3"
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_dir / "ca1.pem"))
    with _tls_server("good") as (port, req_log):
        got, _ = fetch_remote_zip_member(
            f"https://localhost:{port}/redir.zip",
            "t.tsv",
            expected_sha256=_sha256(payload),
            allow_loopback_http=True,
            timeout=5,
        )
        assert got == payload
        assert any(method == "HEAD" for method, _, _ in req_log)
        assert any(method == "GET" for method, _, _ in req_log)
        assert {hdrs.get("User-Agent") for _, _, hdrs in req_log} == {"Python-urllib/3"}
        header_names = {k.lower() for _, _, hdrs in req_log for k in hdrs}
        assert not (header_names & {"from", "cookie", "authorization", "referer"})

    with _tls_server("wrongname") as (port, _):
        with pytest.raises(DataFetchError):
            fetch_remote_zip_member(f"https://localhost:{port}/a.zip", "t.tsv", allow_loopback_http=True, timeout=5)

    monkeypatch.setenv("SSL_CERT_FILE", str(cert_dir / "ca2.pem"))
    with _tls_server("good") as (port, _):
        with pytest.raises(DataFetchError):
            fetch_remote_zip_member(f"https://localhost:{port}/a.zip", "t.tsv", allow_loopback_http=True, timeout=5)


def test_ssrf_url_policy_dns_pinning_and_proxy_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enforce URL credential/zone-id rejection, multi-IP/loopback DNS checks, DNS pinning, and proxy isolation."""
    for cred_url in (
        "https://" + "user:pw@" + "example.org/a.zip",
        "https://" + "user@" + "example.org/a.zip",
        "https://" + "example.org@" + "evil.org/a.zip",
    ):
        with pytest.raises(InsecureSourceError, match="credentials"):
            validate_remote_url(cred_url)

    for zone_url in ("https://[fe80::1%25eth0]/a.zip", "https://[fe80::1%eth0]/a.zip"):
        with pytest.raises(InsecureSourceError, match="zone"):
            validate_remote_url(zone_url)

    # allow_loopback_http=True must still refuse non-loopback IPs returned for localhost
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", port))],
    )
    with pytest.raises(InsecureSourceError, match="disallowed IP"):
        fetch_remote_zip_member("http://localhost:9999/a.zip", "a.txt", allow_loopback_http=True)

    # Mixed DNS answer (public IP first, private IP second) must be refused
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *_a, **_kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", port)),
        ],
    )
    with pytest.raises(InsecureSourceError, match="disallowed IP"):
        fetch_remote_zip_member("https://data.example.org/a.zip", "a.txt")
    monkeypatch.undo()

    # DNS pinning: one getaddrinfo per HTTP request, no reresolution at connect, no socket.create_connection
    payload = b"gene\tval\nG1\t1\n"
    archive = _build_multi_member_zip("m.tsv", payload, padding_bytes=8192)
    real_gai = socket.getaddrinfo
    gai_calls: list[str] = []

    def counting_gai(host: str, *args: object, **kwargs: object):
        gai_calls.append(host)
        return real_gai("127.0.0.1", *args, **kwargs)

    def forbid_create_connection(*_args: object, **_kwargs: object):
        raise AssertionError("socket.create_connection must not be called")

    with _range_server(archive, mode="range") as (url_ip, state):
        port = int(url_ip.rsplit(":", 1)[1].split("/", 1)[0])
        monkeypatch.setattr(socket, "getaddrinfo", counting_gai)
        monkeypatch.setattr(socket, "create_connection", forbid_create_connection)
        got, _ = fetch_remote_zip_member(f"http://localhost:{port}/archive.zip", "m.tsv", allow_loopback_http=True)
        assert got == payload
        assert len(gai_calls) == len(state["requests"])
        monkeypatch.undo()

        # Unpinned connection fails loudly rather than falling back to socket.create_connection
        conn = data_fetch._PinnedHTTPConnection("127.0.0.1", port, pinned_addrs={})
        with pytest.raises(InsecureSourceError, match="Missing pinned DNS resolution"):
            conn.connect()

        # Environment proxy variables are ignored and decoy proxy receives zero connections
        proxy_sock = socket.socket()
        proxy_sock.bind(("127.0.0.1", 0))
        proxy_sock.listen(5)
        proxy_sock.settimeout(0.1)
        proxy_hits: list[int] = []
        stop_proxy = threading.Event()

        def watch_proxy() -> None:
            while not stop_proxy.is_set():
                try:
                    c, _ = proxy_sock.accept()
                    proxy_hits.append(1)
                    c.close()
                except OSError:
                    pass

        pt = threading.Thread(target=watch_proxy, daemon=True)
        pt.start()
        try:
            proxy_url = f"http://127.0.0.1:{proxy_sock.getsockname()[1]}"
            for env_key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
                monkeypatch.setenv(env_key, proxy_url)
            monkeypatch.setenv("no_proxy", "")
            monkeypatch.setenv("NO_PROXY", "")
            got_p, _ = fetch_remote_zip_member(f"http://localhost:{port}/archive.zip", "m.tsv", allow_loopback_http=True)
            assert got_p == payload
            assert proxy_hits == []
        finally:
            stop_proxy.set()
            pt.join(timeout=2)
            proxy_sock.close()


def test_range_strictness_and_zip_integrity_guards() -> None:
    """Kill HTTP Range header strictness and ZIP structural/decompression integrity mutants."""
    payload = b"hello crc and integrity\n"
    buf_stored = io.BytesIO()
    with zipfile.ZipFile(buf_stored, "w") as zf:
        zf.writestr("a.txt", payload, compress_type=zipfile.ZIP_STORED)
    stored_zip = buf_stored.getvalue()

    buf_deflated = io.BytesIO()
    with zipfile.ZipFile(buf_deflated, "w") as zf:
        zf.writestr("a.txt", payload, compress_type=zipfile.ZIP_DEFLATED)
    deflated_zip = buf_deflated.getvalue()

    # 1. HEAD omitting Accept-Ranges: bytes must fall through to Range: bytes=0-0 probe
    head_omit_reqs: list[tuple[str, str | None]] = []

    class HeadNoAcceptRangesHandler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            return

        def do_HEAD(self) -> None:
            head_omit_reqs.append(("HEAD", None))
            self.send_response(200)
            self.send_header("Content-Length", str(len(stored_zip)))
            self.end_headers()

        def do_GET(self) -> None:
            rng = self.headers["Range"]
            head_omit_reqs.append(("GET", rng))
            s_str, e_str = rng[len("bytes="):].split("-", 1)
            s, e = int(s_str), min(int(e_str), len(stored_zip) - 1)
            body = stored_zip[s : e + 1]
            self.send_response(206)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {s}-{e}/{len(stored_zip)}")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with _custom_http_server(HeadNoAcceptRangesHandler) as base:
        got, _ = fetch_remote_zip_member(f"{base}/a.zip", "a.txt", allow_loopback_http=True)
        assert got == payload
        assert ("GET", "bytes=0-0") in head_omit_reqs

    # 2. Content-Range start/end mismatch on 206 must raise RangeNotSupportedError
    class BadContentRangeHandler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            return

        def do_HEAD(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(stored_zip)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        def do_GET(self) -> None:
            rng = self.headers["Range"]
            s_str, e_str = rng[len("bytes="):].split("-", 1)
            s, e = int(s_str), min(int(e_str), len(stored_zip) - 1)
            body = stored_zip[s : e + 1]
            wrong_start = 0 if s > 0 else 1
            wrong_end = wrong_start + len(body) - 1
            self.send_response(206)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {wrong_start}-{wrong_end}/{len(stored_zip)}")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with _custom_http_server(BadContentRangeHandler) as base:
        with pytest.raises(RangeNotSupportedError, match="does not match"):
            fetch_remote_zip_member(f"{base}/a.zip", "a.txt", allow_loopback_http=True)

    # 3. CRC-32 mismatch (without expected_sha256)
    bad_crc = bytearray(deflated_zip)
    cd_pos = bad_crc.rfind(b"PK\x01\x02")
    orig_crc = struct.unpack_from("<I", bad_crc, cd_pos + 16)[0]
    struct.pack_into("<I", bad_crc, cd_pos + 16, orig_crc ^ 0x1)
    with _range_server(bytes(bad_crc), mode="range") as (url, _):
        with pytest.raises(CorruptZipError, match="CRC-32"):
            fetch_remote_zip_member(url, "a.txt", allow_loopback_http=True)

    # 4. Duplicate Central Directory entries
    dup_buf = io.BytesIO()
    with zipfile.ZipFile(dup_buf, "w") as zf:
        zf.writestr("dup.tsv", b"first\n", compress_type=zipfile.ZIP_STORED)
        zf.writestr("dup.tsv", b"second\n", compress_type=zipfile.ZIP_STORED)
    with _range_server(dup_buf.getvalue(), mode="range") as (url, _):
        with pytest.raises(CorruptZipError, match="Duplicate"):
            fetch_remote_zip_member(url, "dup.tsv", allow_loopback_http=True)

    # 5. Encrypted member flag rejected even on ZIP_STORED
    enc = bytearray(stored_zip)
    struct.pack_into("<H", enc, 6, struct.unpack_from("<H", enc, 6)[0] | 0x1)
    enc_cd = enc.rfind(b"PK\x01\x02")
    struct.pack_into("<H", enc, enc_cd + 8, struct.unpack_from("<H", enc, enc_cd + 8)[0] | 0x1)
    with _range_server(bytes(enc), mode="range") as (url, _):
        with pytest.raises(UnsafeZipMemberError, match="Encrypted"):
            fetch_remote_zip_member(url, "a.txt", allow_loopback_http=True)

    # 6. Central Directory size exceeding max_cd_bytes
    with _range_server(stored_zip, mode="range") as (url, _):
        with pytest.raises(UnsafeZipMemberError, match="Central Directory size"):
            fetch_remote_zip_member(url, "a.txt", max_cd_bytes=16, allow_loopback_http=True)

    # 7. Central Directory bounds outside archive / past EOCD
    bad_cd_bounds = bytearray(stored_zip)
    eocd_pos = bad_cd_bounds.rfind(b"PK\x05\x06")
    struct.pack_into("<I", bad_cd_bounds, eocd_pos + 16, eocd_pos)
    with _range_server(bytes(bad_cd_bounds), mode="range") as (url, _):
        with pytest.raises(CorruptZipError, match="bounds fall outside"):
            fetch_remote_zip_member(url, "a.txt", allow_loopback_http=True)

    # 8. Invalid LFH signature (ZIP_STORED so body still decodes if guard were missing)
    bad_lfh = bytearray(stored_zip)
    bad_lfh[0:4] = b"XXXX"
    with _range_server(bytes(bad_lfh), mode="range") as (url, _):
        with pytest.raises(CorruptZipError, match="Invalid Local File Header signature"):
            fetch_remote_zip_member(url, "a.txt", allow_loopback_http=True)

    # 9. LFH payload extending past Central Directory
    past_cd = bytearray(stored_zip)
    struct.pack_into("<H", past_cd, 28, 300)
    with _range_server(bytes(past_cd), mode="range") as (url, _):
        with pytest.raises(CorruptZipError, match="extends past Central Directory"):
            fetch_remote_zip_member(url, "a.txt", allow_loopback_http=True)

    # 10. Multi-disk CD entry (disk_start != 0)
    multidisk = bytearray(stored_zip)
    md_cd = multidisk.rfind(b"PK\x01\x02")
    struct.pack_into("<H", multidisk, md_cd + 34, 1)
    with _range_server(bytes(multidisk), mode="range") as (url, _):
        with pytest.raises(CorruptZipError, match="Multi-disk"):
            fetch_remote_zip_member(url, "a.txt", allow_loopback_http=True)

    # 11. Decompressed size mismatch vs CD uncomp_size (CRC matches actual 5-byte output)
    short_payload = b"short"
    short_buf = io.BytesIO()
    with zipfile.ZipFile(short_buf, "w") as zf:
        zf.writestr("s.txt", short_payload, compress_type=zipfile.ZIP_DEFLATED)
    short_zip = bytearray(short_buf.getvalue())
    short_cd = short_zip.rfind(b"PK\x01\x02")
    struct.pack_into("<I", short_zip, short_cd + 24, 20)
    with _range_server(bytes(short_zip), mode="range") as (url, _):
        with pytest.raises(UnsafeZipMemberError, match="decompressed to 5 bytes, header declared 20"):
            fetch_remote_zip_member(url, "s.txt", allow_loopback_http=True)

    # 12. Truncated LZMA stream with EOS flag (flags & 0x2): all bytes decode, CRC matches, eof is False
    lz_raw_buf = io.BytesIO()
    with zipfile.ZipFile(lz_raw_buf, "w") as zf:
        zf.writestr("lz.txt", b"hello world " * 20, compress_type=zipfile.ZIP_LZMA)
    lz_raw = lz_raw_buf.getvalue()
    with zipfile.ZipFile(io.BytesIO(lz_raw)) as zf:
        zi = zf.getinfo("lz.txt")
    lfh_nlen, lfh_elen = struct.unpack_from("<HH", lz_raw, 26)
    lz_data_off = 30 + lfh_nlen + lfh_elen
    lz_comp_trunc = lz_raw[lz_data_off : lz_data_off + zi.compress_size - 1]
    raw_name = b"lz.txt"
    lz_flags = zi.flag_bits | 0x2
    trunc_lfh = struct.pack(
        "<4sHHHHHIIIHH", b"PK\x03\x04", 63, lz_flags, 14, 0, 0, zi.CRC, len(lz_comp_trunc), zi.file_size, len(raw_name), 0
    ) + raw_name
    trunc_local = trunc_lfh + lz_comp_trunc
    trunc_cd = struct.pack(
        "<4sHHHHHHIIIHHHHHII",
        b"PK\x01\x02", (3 << 8) | 63, 63, lz_flags, 14, 0, 0, zi.CRC, len(lz_comp_trunc), zi.file_size,
        len(raw_name), 0, 0, 0, 0, 0o100644 << 16, 0,
    ) + raw_name
    trunc_eocd = struct.pack("<4sHHHHIIH", b"PK\x05\x06", 0, 0, 1, 1, len(trunc_cd), len(trunc_local), 0)
    trunc_lz_zip = trunc_local + trunc_cd + trunc_eocd
    with _range_server(trunc_lz_zip, mode="range") as (url, _):
        with pytest.raises(CorruptZipError, match="Truncated compressed stream"):
            fetch_remote_zip_member(url, "lz.txt", allow_loopback_http=True)


def test_staging_guards_and_checker_tier_cycle_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kill staging symlink/mismatch and checker staged-sheet, derived-cycle, and 512 MiB tier mutants."""
    # 1. local_name escaping input_dir through a symlinked subdirectory & staged hash mismatch
    payload = b"col1\tcol2\n1\t2\n"
    archive = _build_multi_member_zip("dir/m.tsv", payload, padding_bytes=4096)
    outside = tmp_path / "outside"
    outside.mkdir()
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "escape_sub").symlink_to(outside)

    ds_fetch = tmp_path / "ds_fetch"
    ds_fetch.mkdir()
    with _range_server(archive, mode="range") as (url, _):
        man_escape = {
            "sources": [
                {
                    "kind": "remote_archive_member",
                    "url": url,
                    "archive_member": "dir/m.tsv",
                    "local_name": "escape_sub/out.tsv",
                    "sha256": _sha256(payload),
                    "bytes": len(payload),
                }
            ]
        }
        (ds_fetch / "manifest.yaml").write_text(yaml.safe_dump(man_escape, sort_keys=False), encoding="utf-8")
        with pytest.raises(UnsafeZipMemberError, match="escapes input_dir"):
            fetch_manifest_archive_members(ds_fetch, staging, allow_loopback_http=True)
        assert not (outside / "out.tsv").exists()

        # Staged file whose content does not match manifest pin must fail loudly
        (staging / "m.tsv").write_bytes(b"corrupted staged content\n")
        man_mismatch = {
            "sources": [
                {
                    "kind": "remote_archive_member",
                    "url": url,
                    "archive_member": "dir/m.tsv",
                    "local_name": "m.tsv",
                    "sha256": _sha256(payload),
                    "bytes": len(payload),
                }
            ]
        }
        (ds_fetch / "manifest.yaml").write_text(yaml.safe_dump(man_mismatch, sort_keys=False), encoding="utf-8")
        with pytest.raises(ChecksumMismatchError, match="does not match manifest pin"):
            fetch_manifest_archive_members(ds_fetch, staging, allow_loopback_http=True)

    # 2. Checker: tampered staged copy of contributor_sample_sheet, derived_from cycle, and 512 MiB member cap
    root = _setup_kan118_mini_root(tmp_path)
    ds = root / "datasets" / "GSE_DEMO_01"
    shutil.copytree(DEMO_DS, ds, ignore=shutil.ignore_patterns("fixtures"))
    committed_sheet = ds / "sample_sheet.tsv"
    shutil.copyfile(DEMO_DS / "fixtures" / "sample_sheet.tsv", committed_sheet)
    sheet_bytes = committed_sheet.read_bytes()

    staged_dir = tmp_path / "chk_staging"
    staged_dir.mkdir()
    raw_counts = (DEMO_DS / "fixtures" / "raw_counts.tsv").read_bytes()
    (staged_dir / "raw_counts.tsv").write_bytes(raw_counts)
    (staged_dir / "sample_sheet.tsv").write_bytes(b"tampered staged sheet\n")

    man = yaml.safe_load((ds / "manifest.yaml").read_text(encoding="utf-8"))
    man["sources"] = [
        {
            "kind": "contributor_sample_sheet",
            "url": None,
            "local_name": "sample_sheet.tsv",
            "sha256": _sha256(sheet_bytes),
            "bytes": len(sheet_bytes),
        },
        {
            "kind": "remote_archive_member",
            "url": "https://example.org/archive.zip",
            "archive_member": "raw_counts.tsv",
            "local_name": "raw_counts.tsv",
            "sha256": _sha256(raw_counts),
            "bytes": len(raw_counts),
        },
    ]
    (ds / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")

    res_tampered_staged, _ = check_dataset_dir(ds, input_dir=staged_dir, repo_root=root, static_only=True)
    assert not res_tampered_staged.passed
    assert any("staged sample_sheet.tsv" in err for err in res_tampered_staged.hard_errors)

    # Remove tampered staged sample_sheet.tsv, test _size_tier_cap(remote_archive_member) + st_size check
    (staged_dir / "sample_sheet.tsv").unlink()
    oversized_bytes = b"X" * 150
    (staged_dir / "raw_counts.tsv").write_bytes(oversized_bytes)
    man_tier = yaml.safe_load(yaml.safe_dump(man))
    man_tier["sources"][1]["bytes"] = 50
    man_tier["sources"][1]["sha256"] = _sha256(oversized_bytes)
    (ds / "manifest.yaml").write_text(yaml.safe_dump(man_tier, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(checker, "MAX_REMOTE_ARCHIVE_MEMBER_BYTES", 100)
    res_tier, _ = check_dataset_dir(ds, input_dir=staged_dir, repo_root=root, static_only=True)
    assert not res_tier.passed
    assert any("150 bytes > 100 byte cap" in err for err in res_tier.hard_errors)
    monkeypatch.undo()

    # Cyclic derived_from dependency chain
    derive_script = ds / "derive.py"
    derive_script.write_text("print('noop')\n", encoding="utf-8")
    script_sha = _sha256(derive_script.read_bytes())
    sha_a = _sha256(b"a")
    sha_b = _sha256(b"b")
    man_cycle = yaml.safe_load(yaml.safe_dump(man))
    man_cycle["sources"] = [
        {
            "kind": "derived",
            "url": None,
            "local_name": "a.tsv",
            "sha256": sha_a,
            "bytes": 1,
            "derived_from": [{"local_name": "b.tsv", "sha256": sha_b}],
            "derived_script": "derive.py",
            "derived_script_sha256": script_sha,
            "derived_command": "python3 derive.py b.tsv a.tsv",
        },
        {
            "kind": "derived",
            "url": None,
            "local_name": "b.tsv",
            "sha256": sha_b,
            "bytes": 1,
            "derived_from": [{"local_name": "a.tsv", "sha256": sha_a}],
            "derived_script": "derive.py",
            "derived_script_sha256": script_sha,
            "derived_command": "python3 derive.py a.tsv b.tsv",
        },
    ]
    (ds / "manifest.yaml").write_text(yaml.safe_dump(man_cycle, sort_keys=False), encoding="utf-8")
    _, _, cycle_errs = load_dataset_docs(ds, root)
    assert any("cyclic derived_from" in err for err in cycle_errs)
