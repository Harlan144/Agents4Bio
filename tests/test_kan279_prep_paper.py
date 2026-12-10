"""KAN-279: offline unit tests for ``a4b prep-paper`` single-command mechanical staging.

Every test runs 100% offline with mocked HTTP/gh/subprocess calls and invented paper data.
No Pillow import is required at collection time so ``pip install -e ".[dev]"`` collects and passes cleanly.
"""

from __future__ import annotations

import email.message
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import urllib.response
import zipfile
import zlib
from typing import Any

import pytest
import yaml

from a4b import data_tables, figures, grounding, paper_check_v02, paper_search, paper_text, prep_paper, schema_v02
from a4b.cli import main
from a4b.yaml_bounds import BoundedSafeLoader

PMCID = "PMC900000001"
BASE = figures.BASE
PREFIX = f"s3://{figures.BUCKET}/{PMCID}.2/"
REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_MIRROR_VERSIONS = paper_text._mirror_versions
REAL_SOCKET_CONNECT = socket.socket.connect
REAL_CREATE_CONNECTION = socket.create_connection

# Minimal valid 2x2 lossless WebP (38 bytes), constructed offline with no runtime Pillow dependency.
_TINY_WEBP_BYTES = (
    b"RIFF\x1e\x00\x00\x00WEBPVP8L\x11\x00\x00\x00/\x01@\x00\x00\x07P\xbcRT\xba\xff\x81\x88\xe8\x7f\x00\x00"
)


def _md5(body: bytes) -> str:
    return hashlib.md5(body).hexdigest()


def _make_webp_bytes() -> bytes:
    return _TINY_WEBP_BYTES


def _make_png_bytes() -> bytes:
    """Build a valid 2x2 RGB PNG using stdlib zlib + struct only."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    raw = b"\x00" + b"\xc8\x28\x28" * 2 + b"\x00" + b"\xc8\x28\x28" * 2
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def _make_zip_bytes(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in members.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _parse_sentences_tsv(tsv_text: str) -> tuple[list[str], list[dict[str, str]]]:
    lines = [ln for ln in tsv_text.split("\n") if ln]
    header = lines[0].split("\t")
    rows = [dict(zip(header, ln.split("\t"))) for ln in lines[1:]]
    return header, rows


def _pillow_available() -> bool:
    try:
        from PIL import Image  # noqa: F401
    except ImportError:
        return False
    return True


def _stub_webp_converter(src_path: Path, dst_path: Path, stage_dir: Path) -> None:
    prep_paper._assert_safe_output_file(dst_path, stage_dir)
    if not src_path.read_bytes().startswith(b"RIFF"):
        raise ValueError("not a WEBP file")
    dst_path.write_bytes(_make_png_bytes())


def _make_jats_xml(
    pmcid: str = PMCID,
    *,
    cc_url: str = "https://creativecommons.org/licenses/by/4.0/",
    fig_hrefs: tuple[str, ...] = ("fig1_plot.webp", "fig2_panel.png"),
    supp_hrefs: tuple[str, ...] = ("Table_S1.xlsx",),
    include_title: bool = True,
) -> bytes:
    figs = "".join(
        f'<fig id="f{i}"><label>Figure {i}</label><graphic xlink:href="{href}"/></fig>'
        for i, href in enumerate(fig_hrefs, start=1)
    )
    supps = "".join(
        f'<supplementary-material id="s{i}" xlink:href="{href}" mimetype="application" mime-subtype="vnd.ms-excel">'
        f"<label>Supplementary Table {i}</label><caption><p>Summary measurements for table {i}.</p></caption>"
        f"</supplementary-material>"
        for i, href in enumerate(supp_hrefs, start=1)
    )
    title_block = (
        "<title-group><article-title>Synthetic perturbation of GeneA regulates cellular survival</article-title></title-group>"
        if include_title
        else ""
    )
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<article xmlns:xlink="http://www.w3.org/1999/xlink">
  <front>
    <journal-meta>
      <journal-title-group>
        <journal-title>Example Journal of Experimental Biology</journal-title>
      </journal-title-group>
    </journal-meta>
    <article-meta>
      <article-id pub-id-type="pmc">{pmcid}</article-id>
      <article-id pub-id-type="pmid">98765432</article-id>
      <article-id pub-id-type="doi">10.1234/example.2025.001</article-id>
      {title_block}
      <pub-date pub-type="epub">
        <year>2025</year>
      </pub-date>
      <permissions>
        <license xlink:href="{cc_url}">
          <license-p>Open access under {cc_url}</license-p>
        </license>
      </permissions>
    </article-meta>
  </front>
  <body>
    <sec>
      <title>Results</title>
      <p>Knockout of GeneA reduced colony formation by 42% (p = 0.002). Rescue with wild\u2013type GeneA restored baseline growth!</p>
      <p>\u201cQuoted\u201d opening sentence reports clear survival benefit across cohorts? Yes, in all replicates.</p>
      {figs}
      {supps}
    </sec>
  </body>
</article>
"""
    return xml.encode("utf-8")


def _mirror_replies(
    xml: bytes,
    *,
    pmcid: str = PMCID,
    license_code: str | None = "CC BY",
    images: dict[str, bytes] | None = None,
    extra_media: dict[str, bytes] | None = None,
    xml_md5_override: str | None = None,
) -> dict[str, bytes]:
    imgs = images if images is not None else {"fig1_plot.webp": _make_webp_bytes(), "fig2_panel.png": _make_png_bytes()}
    extras = extra_media if extra_media is not None else {"Table_S1.xlsx": b"PK\x03\x04dummy"}
    all_media = {**imgs, **extras}
    prefix = f"s3://{figures.BUCKET}/{pmcid}.2/"
    meta = {
        "pmcid": pmcid,
        "version": 2,
        "is_pmc_openaccess": True,
        "license_code": license_code,
        "xml_url": f"{prefix}{pmcid}.2.xml?md5={xml_md5_override or _md5(xml)}",
        "media_urls": [f"{prefix}{name}?md5={_md5(body)}" for name, body in all_media.items()],
    }
    meta_bytes = json.dumps(meta).encode("utf-8")
    paper_listing = (
        f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        f"<Prefix>{pmcid}.</Prefix><IsTruncated>false</IsTruncated>"
        f"<CommonPrefixes><Prefix>{pmcid}.2/</Prefix></CommonPrefixes>"
        f"</ListBucketResult>"
    ).encode("utf-8")
    fig_listing = (
        f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        f"<Contents><Key>metadata/{pmcid}.2.json</Key></Contents>"
        f"</ListBucketResult>"
    ).encode("utf-8")
    replies: dict[str, bytes] = {
        f"{paper_text.MIRROR}/?list-type=2&prefix={pmcid}.&delimiter=/": paper_listing,
        f"{paper_text.MIRROR}/{pmcid}.2/{pmcid}.2.json": meta_bytes,
        f"{paper_text.MIRROR}/{pmcid}.2/{pmcid}.2.xml": xml,
        f"{BASE}/?list-type=2&prefix=metadata/{pmcid}.&delimiter=/": fig_listing,
        f"{BASE}/metadata/{pmcid}.2.json": meta_bytes,
    }
    for name, body in all_media.items():
        replies[f"{BASE}/{pmcid}.2/{name}"] = body
    return replies


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("offline test attempted live network access")

    monkeypatch.setattr(paper_text, "_mirror_versions", REAL_MIRROR_VERSIONS)
    monkeypatch.setattr(paper_text, "_http_get", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(figures, "PAUSE_SECONDS", 0)
    monkeypatch.setattr(paper_text, "PAUSE_SECONDS", 0)


@pytest.fixture
def serve_http(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(replies: dict[str, bytes]) -> list[str]:
        asked: list[str] = []

        def fake_get(url: str) -> bytes:
            asked.append(url)
            if url not in replies:
                raise urllib.error.HTTPError(url, 404, "Not Found", None, None)  # type: ignore[arg-type]
            return replies[url]

        monkeypatch.setattr(paper_text, "_http_get", fake_get)
        return asked

    return install


@pytest.mark.parametrize(
    "bad_pmcid",
    ["pmc123", "PMC", "PMC123abc", "PMC123/../x", "PMC\u0661\u0662", "12345", "", "PMC123\n", "PMC" + "1" * 13],
)
def test_invalid_pmcid_refused(tmp_path: Path, bad_pmcid: str, capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["prep-paper", bad_pmcid, "--out", str(tmp_path / "scratch"), "--skip-pr-check"])
    assert rc == 1
    assert "invalid PMCID" in capsys.readouterr().err


def test_git_repo_boundary_and_control_char_refusal(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "fake_repo"
    (repo / ".git").mkdir(parents=True)
    inside = repo / "scratch"
    rc = main(["prep-paper", PMCID, "--out", str(inside), "--skip-pr-check"])
    assert rc == 1
    assert "inside a git repository" in capsys.readouterr().err
    assert not inside.exists()

    worktree = tmp_path / "fake_wt"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: ../somewhere\n", encoding="utf-8")
    with pytest.raises(prep_paper.PrepRefusedError, match="inside a git repository"):
        prep_paper.validate_scratch_out(worktree / "nested" / "scratch", PMCID)

    with pytest.raises(prep_paper.PrepRefusedError, match="traversal"):
        prep_paper.validate_scratch_out(str(tmp_path / "a" / ".." / "b"), PMCID)

    with pytest.raises(prep_paper.PrepRefusedError, match="control characters"):
        prep_paper.validate_scratch_out(str(tmp_path / "bad\x07dir"), PMCID)


def test_symlink_and_write_path_guards(tmp_path: Path) -> None:
    real_outside = tmp_path / "real_outside"
    real_outside.mkdir()
    link_outside = tmp_path / "link_outside"
    link_outside.symlink_to(real_outside)

    # --out itself being a link outside any git repo (e.g. macOS /tmp or a cloud-storage link) is allowed (N4)
    assert prep_paper.validate_scratch_out(link_outside, PMCID) == real_outside / PMCID

    # Symlinked ancestor directory outside any git repo is also allowed
    assert prep_paper.validate_scratch_out(link_outside / "nested", PMCID) == real_outside / "nested" / PMCID

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    # Symlink outside pointing INTO a git repo -> caught by resolved-path git check (N12)
    link_to_repo = tmp_path / "link_to_repo"
    link_to_repo.symlink_to(repo)
    with pytest.raises(prep_paper.PrepRefusedError, match="inside a git repository"):
        prep_paper.validate_scratch_out(link_to_repo, PMCID)
    with pytest.raises(prep_paper.PrepRefusedError, match="inside a git repository"):
        prep_paper.validate_scratch_out(link_to_repo / "scratch", PMCID)

    # Symlink INSIDE a git repo pointing OUTSIDE -> caught by logical-path git check (N12)
    link_out_of_repo = repo / "link_out_of_repo"
    link_out_of_repo.symlink_to(real_outside)
    with pytest.raises(prep_paper.PrepRefusedError, match="inside a git repository"):
        prep_paper.validate_scratch_out(link_out_of_repo, PMCID)

    # Symlinked <out>/<PMCID> directory is refused
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / PMCID).symlink_to(real_outside)
    with pytest.raises(prep_paper.PrepRefusedError, match="symbolic link"):
        prep_paper.validate_scratch_out(scratch, PMCID)

    # Symlinked figures subdir is refused
    scratch2 = tmp_path / "scratch2"
    stage2 = scratch2 / PMCID
    stage2.mkdir(parents=True)
    (stage2 / "figures").symlink_to(real_outside)
    with pytest.raises(prep_paper.PrepRefusedError, match="symbolic link"):
        prep_paper.validate_scratch_out(scratch2, PMCID)

    # _assert_safe_output_file guards: directory target, symlink target, symlink parent, escape, and git repo target
    dir_target = stage2 / "text.txt"
    dir_target.mkdir()
    with pytest.raises(prep_paper.PrepRefusedError, match="exists as a folder"):
        prep_paper._assert_safe_output_file(dir_target, stage2)

    sym_target = stage2 / "sym.txt"
    sym_target.symlink_to(real_outside / "x")
    with pytest.raises(prep_paper.PrepRefusedError, match="symbolic link"):
        prep_paper._assert_safe_output_file(sym_target, stage2)

    real_sub = stage2 / "real_sub"
    real_sub.mkdir()
    sym_parent = stage2 / "sym_sub"
    sym_parent.symlink_to(real_sub)
    with pytest.raises(prep_paper.PrepRefusedError, match="symbolic link parent"):
        prep_paper._assert_safe_output_file(sym_parent / "file.txt", stage2)

    with pytest.raises(prep_paper.PrepRefusedError, match="escapes staging folder"):
        prep_paper._assert_safe_output_file(real_outside / "escaped.txt", stage2)

    repo_stage = repo / PMCID
    repo_stage.mkdir()
    with pytest.raises(prep_paper.PrepRefusedError, match="inside a git repository"):
        prep_paper._assert_safe_output_file(repo_stage / "text.txt", repo_stage)

    # Symlinked --papers-root is refused by write_paper_yaml_if_absent (N12)
    sym_papers = tmp_path / "sym_papers"
    sym_papers.symlink_to(real_outside)
    with pytest.raises(prep_paper.PrepRefusedError, match="symbolic link"):
        prep_paper.write_paper_yaml_if_absent(PMCID, sym_papers, 'schema_version: "0.4"\n')


def test_symlinked_parent_and_leaf_out_succeed_outside_repo_and_refuse_git_repo(
    tmp_path: Path,
    serve_http: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    xml = _make_jats_xml()
    serve_http(_mirror_replies(xml))
    monkeypatch.setattr(
        data_tables,
        "fetch_epmc_supplement_zip",
        lambda pid: _make_zip_bytes({"Table_S1.xlsx": b"excel-bytes"}),
    )
    if not _pillow_available():
        monkeypatch.setattr(prep_paper, "_convert_webp_to_png", _stub_webp_converter)

    real_parent = tmp_path / "real_tmp_root"
    real_parent.mkdir()
    symlink_parent = tmp_path / "symlink_tmp_root"
    symlink_parent.symlink_to(real_parent)

    # --out under a symlinked parent succeeds; --skip-pr-check produces EXIT_INCOMPLETE (5)
    out_via_symlink_parent = symlink_parent / "scratch"
    rc = main(["prep-paper", PMCID, "--out", str(out_via_symlink_parent), "--skip-pr-check", "--json"])
    assert rc == prep_paper.EXIT_INCOMPLETE == 5
    captured = capsys.readouterr()
    out_json = json.loads(captured.out)
    assert "pr_check" in captured.err.lower()
    assert (real_parent / "scratch" / PMCID / "text.txt").is_file()
    assert (real_parent / "scratch" / PMCID / "figures" / "fig1_plot.png").is_file()
    assert out_json["figures"]["status"] == "ok"

    # --out itself being a symlink outside any git repo (macOS /tmp / Dropbox style) also succeeds (N4)
    rc_leaf = main(["prep-paper", PMCID, "--out", str(symlink_parent), "--skip-pr-check", "--json"])
    assert rc_leaf == 5
    capsys.readouterr()

    # --out ending in <PMCID> as a symlink leaf is refused
    sym_pmcid_out = tmp_path / PMCID
    sym_pmcid_out.symlink_to(real_parent)
    with pytest.raises(prep_paper.PrepRefusedError, match="symbolic link"):
        prep_paper.validate_scratch_out(sym_pmcid_out, PMCID)

    # --out pointing to an existing regular file is refused
    not_a_dir = tmp_path / "regular_file.txt"
    not_a_dir.write_text("file", encoding="utf-8")
    with pytest.raises(prep_paper.PrepRefusedError, match="not a folder"):
        prep_paper.validate_scratch_out(not_a_dir, PMCID)

    # --out expands leading tilde to HOME before checking git boundaries
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    expanded_stage = prep_paper.validate_scratch_out(os.path.join("~", "scratch_home"), PMCID)
    assert expanded_stage == (fake_home.resolve() / "scratch_home" / PMCID)
    capsys.readouterr()
    assert (real_parent / PMCID / "text.txt").is_file()

    repo = tmp_path / "git_repo"
    (repo / ".git").mkdir(parents=True)
    symlink_to_repo = tmp_path / "symlink_to_git_repo"
    symlink_to_repo.symlink_to(repo)
    rc_bad = main(["prep-paper", PMCID, "--out", str(symlink_to_repo / "scratch"), "--skip-pr-check"])
    assert rc_bad == 1
    assert "inside a git repository" in capsys.readouterr().err
    assert not (repo / "scratch").exists()


def test_pr_claim_refusal_local_open_merged_and_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1) Local papers/ already contains PMCID
    papers_root = tmp_path / "papers"
    local_dir = papers_root / PMCID[:7] / PMCID
    local_dir.mkdir(parents=True)
    (local_dir / "paper.yaml").write_text(f'schema_version: "0.4"\npaper_id: "{PMCID}"\npmcid: "{PMCID}"\n', encoding="utf-8")

    rc = main(["prep-paper", PMCID, "--out", str(tmp_path / "s1"), "--papers-root", str(papers_root)])
    assert rc == 2
    assert "already entered locally" in capsys.readouterr().err

    # 2) Open PR via gh -> exit 2 with URL and status
    empty_papers = tmp_path / "empty_papers"
    empty_papers.mkdir()
    monkeypatch.setattr(
        prep_paper,
        "_query_prs_via_gh",
        lambda pid, repo: [
            {
                "number": 101,
                "url": "https://github.com/example/repo/pull/101",
                "state": "OPEN",
                "isDraft": True,
                "title": f"{PMCID}: start entry",
                "headRefName": PMCID,
                "updatedAt": "2026-01-01T00:00:00Z",
                "mergedAt": None,
                "closedAt": None,
                "body": f"Paper: {PMCID}\n",
            }
        ],
    )
    rc = main(["prep-paper", PMCID, "--out", str(tmp_path / "s2"), "--papers-root", str(empty_papers)])
    assert rc == 2
    err = capsys.readouterr().err
    assert "open (draft)" in err
    assert "https://github.com/example/repo/pull/101" in err

    # 3) gh fails with RuntimeError (e.g. logged out) -> falls back to GitHub search API and refuses merged PR with exit 2
    def gh_logged_out(pid: str, repo: str) -> list[dict[str, Any]]:
        raise RuntimeError("gh pr list failed: not logged in")

    monkeypatch.setattr(prep_paper, "_query_prs_via_gh", gh_logged_out)
    monkeypatch.setattr(
        prep_paper,
        "_query_prs_via_github_api",
        lambda pid, repo: [
            {
                "number": 88,
                "url": "https://github.com/example/repo/pull/88",
                "state": "MERGED",
                "isDraft": False,
                "title": f"{PMCID}: merged paper",
                "headRefName": "",
                "updatedAt": "2026-01-01T00:00:00Z",
                "mergedAt": "2026-01-02T00:00:00Z",
                "closedAt": "2026-01-02T00:00:00Z",
                "body": "",
            }
        ],
    )
    rc = main(["prep-paper", PMCID, "--out", str(tmp_path / "s3"), "--papers-root", str(empty_papers)])
    assert rc == 2
    err = capsys.readouterr().err
    assert "already merged" in err
    assert "https://github.com/example/repo/pull/88" in err

    # 4) Non-matching prefix PMCID does NOT block; closed unmerged PR only warns; missing local papers_root records exclusion
    monkeypatch.setattr(
        prep_paper,
        "_query_prs_via_github_api",
        lambda pid, repo: [
            {
                "number": 90,
                "url": "https://github.com/example/repo/pull/90",
                "state": "OPEN",
                "isDraft": False,
                "title": f"{PMCID}0: unrelated longer id",
                "headRefName": f"{PMCID}0",
                "updatedAt": "2026-01-01T00:00:00Z",
                "mergedAt": None,
                "closedAt": None,
                "body": "",
            },
            {
                "number": 77,
                "url": "https://github.com/example/repo/pull/77",
                "state": "CLOSED",
                "isDraft": False,
                "title": f"{PMCID}: abandoned draft",
                "headRefName": PMCID,
                "updatedAt": "2026-01-01T00:00:00Z",
                "mergedAt": None,
                "closedAt": "2026-01-03T00:00:00Z",
                "body": "Blocked: step 4, the model declined the paper",
            },
        ],
    )
    missing_papers = tmp_path / "no_such_papers"
    pr_res = prep_paper.check_pr_claims(PMCID, papers_root=missing_papers)
    assert pr_res["method"] == "github_api"
    assert pr_res["open_prs"] == []
    assert pr_res["merged_prs"] == []
    assert len(pr_res["closed_prs"]) == 1
    assert pr_res["closed_prs"][0]["has_blocked_or_declined_note"] is True
    assert any("closed unmerged PR" in w for w in pr_res["warnings"])
    assert any(e["stage"] == "local_papers_check" for e in pr_res["exclusions"])

    # 5) gh missing (FileNotFoundError) also falls back cleanly to GitHub API (N3)
    def gh_missing(pid: str, repo: str) -> list[dict[str, Any]]:
        raise FileNotFoundError("gh CLI is not installed")

    fnf_res = prep_paper.check_pr_claims(
        PMCID,
        papers_root=empty_papers,
        query_gh=gh_missing,
        query_api=lambda pid, repo: [],
    )
    assert fnf_res["method"] == "github_api"

    # 5b) CLI-level gh FileNotFoundError falls back to API and exits 2 when API reports a merged PR
    monkeypatch.setattr(prep_paper, "_query_prs_via_gh", gh_missing)
    monkeypatch.setattr(
        prep_paper,
        "_query_prs_via_github_api",
        lambda pid, repo: [
            {
                "number": 88,
                "url": "https://github.com/example/repo/pull/88",
                "state": "MERGED",
                "isDraft": False,
                "title": f"{PMCID}: merged paper",
                "headRefName": PMCID,
                "updatedAt": "2026-01-01T00:00:00Z",
                "mergedAt": "2026-01-02T00:00:00Z",
                "closedAt": "2026-01-02T00:00:00Z",
                "body": "",
            }
        ],
    )
    rc_fnf_merged = main(["prep-paper", PMCID, "--out", str(tmp_path / "s_fnf_merged"), "--papers-root", str(empty_papers)])
    assert rc_fnf_merged == 2
    assert "#88" in capsys.readouterr().err

    # 6) gh returning >= 30 PRs (full page) fails loudly without falling back to API (N7)
    thirty_other_prs = [
        {"number": i, "url": f"https://github.com/example/repo/pull/{i}", "state": "CLOSED", "isDraft": False,
         "title": f"Other PR {i}", "headRefName": f"other-{i}", "updatedAt": None, "mergedAt": None, "closedAt": None, "body": ""}
        for i in range(1, 31)
    ]
    with pytest.raises(prep_paper.PrepFetchError, match="truncated"):
        prep_paper.check_pr_claims(
            PMCID,
            papers_root=empty_papers,
            query_gh=lambda pid, repo: thirty_other_prs,
            query_api=lambda pid, repo: (_ for _ in ()).throw(AssertionError("API must not run on gh truncation")),
        )

    # 7) Both gh and API fail -> fails loudly with exit 4
    def api_down(pid: str, repo: str) -> list[dict[str, Any]]:
        raise RuntimeError("GitHub search API unreachable")

    monkeypatch.setattr(prep_paper, "_query_prs_via_github_api", api_down)
    rc = main(["prep-paper", PMCID, "--out", str(tmp_path / "s4"), "--papers-root", str(empty_papers)])
    assert rc == 4
    assert "PR claim check failed" in capsys.readouterr().err


def test_gh_subprocess_timeout_and_github_api_hardening(monkeypatch: pytest.MonkeyPatch) -> None:
    # _query_prs_via_gh passes explicit timeout and --limit 31 (N7)
    seen_cmd: list[str] = []
    seen_kwargs: dict[str, Any] = {}
    monkeypatch.setattr(prep_paper.shutil, "which", lambda name: "/usr/bin/gh")

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_cmd[:] = cmd
        seen_kwargs.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

    monkeypatch.setattr(prep_paper.subprocess, "run", fake_run)
    assert prep_paper._query_prs_via_gh(PMCID, "example/repo") == []
    assert seen_kwargs["timeout"] == prep_paper._PR_QUERY_TIMEOUT_S
    assert seen_cmd[seen_cmd.index("--limit") + 1] == str(prep_paper._PR_SEARCH_LIMIT + 1)

    # Invalid token characters refused
    monkeypatch.setenv("GITHUB_TOKEN", "bad token\n")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="invalid characters"):
        prep_paper._query_prs_via_github_api(PMCID, "example/repo")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    # _RefuseRedirect installed + HTTP 403 mentions rate limit
    handlers_installed: list[Any] = []

    class _Fake403Opener:
        def open(self, req: object, timeout: float = 0) -> Any:
            raise urllib.error.HTTPError("https://api.github.com/search/issues", 403, "Forbidden", email.message.Message(), io.BytesIO(b""))

    def capture_opener(*handlers: Any) -> _Fake403Opener:
        handlers_installed.extend(handlers)
        return _Fake403Opener()

    monkeypatch.setattr(prep_paper.urllib.request, "build_opener", capture_opener)
    with pytest.raises(RuntimeError, match="HTTP 403.*rate limit"):
        prep_paper._query_prs_via_github_api(PMCID, "example/repo")
    assert paper_search._RefuseRedirect in handlers_installed

    # Size cap enforced
    class _OversizeResp:
        def __enter__(self) -> "_OversizeResp":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, n: int = -1) -> bytes:
            return b"x" * 65536

    class _OversizeOpener:
        def open(self, req: object, timeout: float = 0) -> _OversizeResp:
            return _OversizeResp()

    monkeypatch.setattr(paper_search, "MAX_RESPONSE_BYTES", 1024)
    monkeypatch.setattr(prep_paper.urllib.request, "build_opener", lambda *a, **k: _OversizeOpener())
    with pytest.raises(RuntimeError, match="exceeded size limit"):
        prep_paper._query_prs_via_github_api(PMCID, "example/repo")
    monkeypatch.setattr(paper_search, "MAX_RESPONSE_BYTES", 32 * 1024 * 1024)

    # incomplete_results=True and truncated total_count both raise RuntimeError
    def _json_opener(payload: dict[str, Any]) -> Any:
        raw = json.dumps(payload).encode("utf-8")

        class _Resp:
            def __init__(self) -> None:
                self._buf = io.BytesIO(raw)

            def __enter__(self) -> "_Resp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)

        class _Op:
            def open(self, req: object, timeout: float = 0) -> _Resp:
                return _Resp()

        return _Op()

    monkeypatch.setattr(
        prep_paper.urllib.request,
        "build_opener",
        lambda *a, **k: _json_opener({"total_count": 3, "incomplete_results": True, "items": []}),
    )
    with pytest.raises(RuntimeError, match="incomplete_results=true"):
        prep_paper._query_prs_via_github_api(PMCID, "example/repo")

    monkeypatch.setattr(
        prep_paper.urllib.request,
        "build_opener",
        lambda *a, **k: _json_opener({"total_count": 5, "incomplete_results": False, "items": []}),
    )
    with pytest.raises(RuntimeError, match="truncated"):
        prep_paper._query_prs_via_github_api(PMCID, "example/repo")

    # Normal merged + draft response parses cleanly
    payload = {
        "total_count": 2,
        "incomplete_results": False,
        "items": [
            {
                "number": 12,
                "html_url": "https://github.com/example/repo/pull/12",
                "state": "closed",
                "draft": False,
                "title": f"{PMCID}: merged paper",
                "updated_at": "2026-01-01T00:00:00Z",
                "closed_at": "2026-01-02T00:00:00Z",
                "body": f"Paper: {PMCID}\n",
                "pull_request": {"merged_at": "2026-01-02T00:00:00Z"},
            },
            {
                "number": 15,
                "html_url": "https://github.com/example/repo/pull/15",
                "state": "open",
                "draft": True,
                "title": f"{PMCID}: draft claim",
                "updated_at": "2026-01-03T00:00:00Z",
                "closed_at": None,
                "body": "",
                "pull_request": {"merged_at": None},
            },
        ],
    }
    monkeypatch.setattr(prep_paper.urllib.request, "build_opener", lambda *a, **k: _json_opener(payload))
    seen_deadlines: list[float | None] = []
    real_stream = data_tables._stream_read_bounded

    def spy_stream(*args: Any, **kwargs: Any) -> bytes:
        seen_deadlines.append(kwargs.get("deadline"))
        return real_stream(*args, **kwargs)

    monkeypatch.setattr(data_tables, "_stream_read_bounded", spy_stream)
    rows = prep_paper._query_prs_via_github_api(PMCID, "example/repo")
    assert len(seen_deadlines) == 1 and seen_deadlines[0] is not None
    assert len(rows) == 2
    assert rows[0]["state"] == "MERGED"
    assert rows[0]["mergedAt"] == "2026-01-02T00:00:00Z"
    assert rows[1]["state"] == "OPEN"
    assert rows[1]["isDraft"] is True


def test_cli_json_errors_and_distinct_usage_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    papers = tmp_path / "papers"
    papers.mkdir()
    entered = tmp_path / "entered"
    (entered / PMCID[:7] / PMCID).mkdir(parents=True)
    (entered / PMCID[:7] / PMCID / "paper.yaml").write_text(f'paper_id: "{PMCID}"\n', encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)

    # Usage errors exit 3 (distinct from 1/2/4) and emit valid JSON when --json is passed (N2, N8)
    rc_usage_plain = main(["prep-paper", PMCID])
    assert rc_usage_plain == prep_paper.EXIT_USAGE == 3
    capsys.readouterr()

    rc_usage_json = main(["prep-paper", PMCID, "--json"])
    assert rc_usage_json == 3
    usage_payload = json.loads(capsys.readouterr().out)
    assert usage_payload["status"] == "failed" and usage_payload["exit_code"] == 3

    rc_unknown_flag = main(["prep-paper", PMCID, "--out", str(tmp_path / "x"), "--no-such-flag"])
    assert rc_unknown_flag == 3
    capsys.readouterr()

    rc_help = main(["prep-paper", "--help"])
    assert rc_help == 3
    capsys.readouterr()

    # Symlink-loop --out is handled as exit 1 (with JSON on --json) on Python 3.10-3.13 (including RuntimeError from resolve)
    loop_out = tmp_path / "loop_out"
    loop_out.symlink_to(loop_out)
    rc_loop_real = main(["prep-paper", PMCID, "--out", str(loop_out), "--skip-pr-check", "--json"])
    assert rc_loop_real == 1
    assert json.loads(capsys.readouterr().out)["exit_code"] == 1

    real_resolve = Path.resolve

    def _resolve_loop_runtime(self: Path, strict: bool = False) -> Path:
        if str(self).startswith(str(loop_out)):
            raise RuntimeError(f"Symlink loop from {str(self)!r}")
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", _resolve_loop_runtime)
    rc_loop_sim = main(["prep-paper", PMCID, "--out", str(loop_out), "--skip-pr-check", "--json"])
    assert rc_loop_sim == 1
    sim_payload = json.loads(capsys.readouterr().out)
    assert sim_payload["status"] == "failed" and sim_payload["exit_code"] == 1
    monkeypatch.setattr(Path, "resolve", real_resolve)

    # Refused (1), claimed (2), fetch failed (4), and unexpected OSError (1) all emit valid JSON on stdout with --json (N2, N9)
    rc_refused = main(["prep-paper", PMCID, "--out", str(repo / "s"), "--papers-root", str(papers), "--json"])
    assert rc_refused == 1
    assert json.loads(capsys.readouterr().out)["exit_code"] == 1

    rc_claimed = main(["prep-paper", PMCID, "--out", str(tmp_path / "c"), "--papers-root", str(entered), "--json"])
    assert rc_claimed == 2
    assert json.loads(capsys.readouterr().out)["exit_code"] == 2

    monkeypatch.setattr(prep_paper, "_query_prs_via_gh", lambda pid, r: [])
    monkeypatch.setattr(prep_paper, "fetch_article_xml", lambda pid: (_ for _ in ()).throw(prep_paper.PrepFetchError("network down")))
    rc_fetch = main(["prep-paper", PMCID, "--out", str(tmp_path / "f"), "--papers-root", str(papers), "--json"])
    assert rc_fetch == 4
    assert json.loads(capsys.readouterr().out)["exit_code"] == 4

    monkeypatch.setattr(prep_paper, "prep_paper", lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")))
    rc_oserr = main(["prep-paper", PMCID, "--out", str(tmp_path / "p"), "--papers-root", str(papers), "--json"])
    assert rc_oserr == 1
    assert json.loads(capsys.readouterr().out)["exit_code"] == 1


def test_supplement_zip_fetch_uses_generic_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_headers: dict[str, str] = {}

    class _FakeResp:
        def __init__(self) -> None:
            self._buf = io.BytesIO(b"PK\x05\x06" + b"\x00" * 18)

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

    class _FakeOpener:
        def open(self, req: urllib.request.Request, timeout: float = 0) -> _FakeResp:
            seen_headers.update({k.lower(): v for k, v in req.header_items()})
            return _FakeResp()

    monkeypatch.setattr(data_tables.urllib.request, "build_opener", lambda *a, **k: _FakeOpener())
    data_tables.fetch_epmc_supplement_zip(PMCID)
    ua = seen_headers.get("user-agent", "")
    assert ua == "Python-urllib/3"
    assert "a4b" not in ua.lower()


def test_full_end_to_end_staging_cli(
    tmp_path: Path,
    serve_http: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    xml = _make_jats_xml()
    serve_http(_mirror_replies(xml))
    monkeypatch.setattr(prep_paper, "_query_prs_via_gh", lambda pid, repo: [])
    monkeypatch.setattr(
        data_tables,
        "fetch_epmc_supplement_zip",
        lambda pid: _make_zip_bytes({"Table_S1.xlsx": b"excel-bytes", "README.txt": b"readme"}),
    )
    if not _pillow_available():
        monkeypatch.setattr(prep_paper, "_convert_webp_to_png", _stub_webp_converter)

    papers_root = tmp_path / "papers"
    papers_root.mkdir()
    scratch = tmp_path / "scratch"
    rc = main(["prep-paper", PMCID, "--out", str(scratch), "--papers-root", str(papers_root), "--json"])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    cli_out = json.loads(captured.out)

    stage = scratch / PMCID
    assert Path(cli_out["stage_dir"]) == stage
    assert cli_out["source"] == f"pmc-mirror:{PMCID}.2"

    # Non---json prints concise human-readable summary instead of raw JSON
    rc_human = main(["prep-paper", PMCID, "--out", str(tmp_path / "scratch_human"), "--papers-root", str(papers_root)])
    assert rc_human == 0
    human_out = capsys.readouterr().out.strip()
    assert human_out.startswith(f"staged {PMCID} -> ")
    assert not human_out.startswith("{")

    # 1) text.txt matches paper_text.jats_to_text
    text_content = (stage / "text.txt").read_text(encoding="utf-8")
    assert text_content == paper_text.jats_to_text(xml)

    # 2) sentences.tsv uses KAN-280 columns, 1-based index, quote safety, and exact paper_check_v02 parity
    header, rows = _parse_sentences_tsv((stage / "sentences.tsv").read_text(encoding="utf-8"))
    assert header == ["sentence_index", "short_anchor", "sentence_sha256", "text"]
    assert len(rows) >= 4
    assert cli_out["text"]["sentence_count"] == len(rows)
    assert [r["sentence_index"] for r in rows] == [str(i) for i in range(1, len(rows) + 1)]
    assert any(r["text"].startswith('"Quoted"') for r in rows)
    for row in rows:
        sent = row["text"]
        expected_loc = paper_check_v02.sentence_locator(sent, text_content)
        assert expected_loc is not None
        assert row["sentence_sha256"] == expected_loc["sentence_sha256"]
        assert row["short_anchor"] == expected_loc["short_anchor"]
        assert grounding.check_closed_access_grounding(row["sentence_sha256"], row["short_anchor"], text_content)

    # 3) figures/*.png includes converted webp -> png with exact (2, 2) IHDR dimensions
    figs_dir = stage / "figures"
    assert (figs_dir / "fig1_plot.webp").is_file()
    assert (figs_dir / "fig1_plot.png").is_file()
    converted_png_bytes = (figs_dir / "fig1_plot.png").read_bytes()
    assert converted_png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert struct.unpack(">II", converted_png_bytes[16:24]) == (2, 2)
    assert (figs_dir / "fig2_panel.png").is_file()
    assert cli_out["figures"]["status"] == "ok"
    assert cli_out["figures"]["converted_pngs"] == [{"source": "fig1_plot.webp", "output": "fig1_plot.png"}]

    # 4) supplements.json lists XML, EPMC ZIP, and mirror non-figure media
    supps = json.loads((stage / "supplements.json").read_text(encoding="utf-8"))
    assert [s["filename"] for s in supps["xml_supplements"]] == ["Table_S1.xlsx"]
    assert supps["xml_supplements"][0]["citable_uri"] == data_tables.epmc_supplement_uri(PMCID)
    assert supps["epmc_zip"]["status"] == "ok"
    zip_by_name = {m["filename"]: m for m in supps["epmc_zip"]["members"]}
    assert zip_by_name["Table_S1.xlsx"]["in_xml"] is True
    assert zip_by_name["README.txt"]["in_xml"] is False
    assert [m["filename"] for m in supps["mirror_non_figure_media"]] == ["Table_S1.xlsx"]
    assert supps["mirror_non_figure_media"][0]["gate_citable"] is True
    assert supps["mirror_media_error"] is None

    # 5) paper_draft.yaml has format 0.4, registry_version, verified JATS fields, and schema-enforced placeholders
    draft_text = (stage / "paper_draft.yaml").read_text(encoding="utf-8")
    draft = yaml.load(draft_text, Loader=BoundedSafeLoader)
    expected_reg_version = prep_paper.read_registry_version(REPO_ROOT)
    assert draft["schema_version"] == "0.4"
    assert isinstance(draft["schema_version"], str)
    assert draft["registry_version"] == expected_reg_version
    assert draft["paper_id"] == PMCID
    assert draft["pmcid"] == PMCID
    assert draft["pmid"] == "98765432"
    assert draft["doi"] == "10.1234/example.2025.001"
    assert draft["title"] == "Synthetic perturbation of GeneA regulates cellular survival"
    assert draft["journal"] == "Example Journal of Experimental Biology"
    assert draft["year"] == 2025
    assert draft["license"] == "CC-BY-4.0"
    assert draft["access_status"] == "open_access_reuse"
    assert draft["kind"] == "TODO_CHOOSE_PAPER_KIND"
    assert draft["retracted"] is None
    assert draft["provenance"] == {"contributor": None, "agent": None, "model": None}
    assert paper_check_v02.verify_epmc_licence(draft, "CC BY", ["https://creativecommons.org/licenses/by/4.0/"]) == []

    # Even if only `kind` is filled, schema validation still refuses retracted/provenance placeholders (F4)
    kind_only = dict(draft, kind="research")
    kind_only_errs = schema_v02.validate(kind_only, "paper")
    assert kind_only_errs
    assert any("provenance" in err for err in kind_only_errs)
    assert any("retracted" in err for err in kind_only_errs)

    # 6) pr_body.md matches template with PMCID filled in
    pr_body = (stage / "pr_body.md").read_text(encoding="utf-8")
    assert pr_body.startswith(f"Paper: {PMCID}\n")
    assert "Agent:" in pr_body and "Model:" in pr_body
    assert "a4b check-paper" in pr_body

    # 7) prep_summary.json written and matches CLI stdout
    summary_on_disk = json.loads((stage / "prep_summary.json").read_text(encoding="utf-8"))
    assert summary_on_disk == cli_out
    assert summary_on_disk["warnings"] == []
    assert summary_on_disk["exclusions"] == []


def test_webp_stdlib_pixel_cap_and_dwebp_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert prep_paper.MAX_FIGURE_PIXELS == 40_000_000
    stage = tmp_path / PMCID
    figs = stage / "figures"
    figs.mkdir(parents=True)

    # Stdlib header parser checks VP8L, VP8X, and refuses PNG/EPS (N5)
    good_webp = figs / "good.webp"
    good_webp.write_bytes(_make_webp_bytes())
    assert prep_paper._read_webp_dimensions(good_webp) == (2, 2)

    vp8x_payload = bytes([0, 0, 0, 0]) + (16000 - 1).to_bytes(3, "little") + (16000 - 1).to_bytes(3, "little")
    huge_webp = figs / "huge.webp"
    huge_webp.write_bytes(b"RIFF" + struct.pack("<I", 4 + 8 + len(vp8x_payload)) + b"WEBP" + b"VP8X" + struct.pack("<I", len(vp8x_payload)) + vp8x_payload)
    assert prep_paper._read_webp_dimensions(huge_webp) == (16000, 16000)

    fake_png = figs / "fake.webp"
    fake_png.write_bytes(_make_png_bytes())
    with pytest.raises(ValueError, match="not a valid WebP"):
        prep_paper._read_webp_dimensions(fake_png)

    # Without Pillow, oversize WebP is refused BEFORE dwebp runs, and normal WebP passes timeout to dwebp (N5)
    monkeypatch.setitem(sys.modules, "PIL", None)
    monkeypatch.setitem(sys.modules, "PIL.Image", None)
    monkeypatch.setattr(prep_paper.shutil, "which", lambda name: "/usr/bin/dwebp" if name == "dwebp" else None)
    calls: list[dict[str, Any]] = []

    def fake_dwebp_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"cmd": cmd, "timeout": kwargs.get("timeout")})
        Path(cmd[cmd.index("-o") + 1]).write_bytes(_make_png_bytes())
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(prep_paper.subprocess, "run", fake_dwebp_run)
    with pytest.raises(ValueError, match="exceed cap"):
        prep_paper._convert_webp_to_png(huge_webp, figs / "huge.png", stage)
    assert calls == []

    prep_paper._convert_webp_to_png(good_webp, figs / "good.png", stage)
    assert len(calls) == 1
    assert calls[0]["timeout"] == prep_paper._CONVERT_TIMEOUT_S


def test_webp_to_png_with_pillow_enforces_format_and_pixel_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pil_image = pytest.importorskip("PIL.Image")
    stage = tmp_path / PMCID
    figs = stage / "figures"
    figs.mkdir(parents=True)

    # Real WEBP converts cleanly
    good_webp = figs / "good.webp"
    good_webp.write_bytes(_make_webp_bytes())
    good_png = figs / "good.png"
    prep_paper._convert_webp_to_png(good_webp, good_png, stage)
    with pil_image.open(good_png) as converted:
        assert converted.format == "PNG"
        assert converted.size == (2, 2)

    # Bypass stdlib pre-check to pin Pillow's own formats=["WEBP"], explicit pixel cap, and DecompressionBombError cap (F5, N17)
    monkeypatch.setattr(prep_paper, "_read_webp_dimensions", lambda p: (1, 1))
    fake_png_as_webp = figs / "disguised_png.webp"
    fake_png_as_webp.write_bytes(_make_png_bytes())
    with pytest.raises(OSError):
        prep_paper._convert_webp_to_png(fake_png_as_webp, figs / "disguised_png.png", stage)

    eps_as_webp = figs / "disguised_eps.webp"
    eps_as_webp.write_bytes(b"%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 10 10\nshowpage\n")
    with pytest.raises(OSError):
        prep_paper._convert_webp_to_png(eps_as_webp, figs / "disguised_eps.png", stage)

    # Cap between 1x and 2x of the 2x2 (4-pixel) image pins explicit img_w * img_h > MAX_FIGURE_PIXELS check
    monkeypatch.setattr(prep_paper, "MAX_FIGURE_PIXELS", 3)
    with pytest.raises(ValueError, match="exceed cap"):
        prep_paper._convert_webp_to_png(good_webp, figs / "over_1x.png", stage)

    # Cap below 0.5x of image pixels pins Pillow's Image.MAX_IMAGE_PIXELS DecompressionBombError path
    monkeypatch.setattr(prep_paper, "MAX_FIGURE_PIXELS", 1)
    with pytest.raises(ValueError, match="pixel cap"):
        prep_paper._convert_webp_to_png(good_webp, figs / "over_2x.png", stage)


def test_licence_veto_md5_mismatch_pmcid_mismatch_and_epmc_fallback(
    tmp_path: Path,
    serve_http: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1) Mirror says CC BY, but XML declares CC BY-NC veto URL -> forced to free_to_read_no_reuse
    veto_xml = _make_jats_xml(cc_url="https://creativecommons.org/licenses/by-nc/4.0/")
    serve_http(_mirror_replies(veto_xml, license_code="CC BY"))
    veto_summary = prep_paper.prep_paper(
        PMCID,
        tmp_path / "scratch_veto",
        skip_pr_check=True,
        convert_webp_fn=_stub_webp_converter,
        fetch_supplement_zip_fn=lambda pid: _make_zip_bytes({"Table_S1.xlsx": b"data"}),
    )
    assert veto_summary["metadata"]["access_status"] == "free_to_read_no_reuse"
    assert veto_summary["metadata"]["licence"] == "CC-BY-NC-4.0"

    # 2) Mirror XML MD5 mismatch raises PrepFetchError
    good_xml = _make_jats_xml()
    serve_http(_mirror_replies(good_xml, xml_md5_override="0" * 32))
    with pytest.raises(prep_paper.PrepFetchError, match="md5"):
        prep_paper.fetch_article_xml(PMCID)

    # 3) JATS XML declaring a different PMCID raises PrepFetchError
    wrong_xml = _make_jats_xml(pmcid="PMC900000999")
    serve_http(_mirror_replies(wrong_xml, pmcid=PMCID))
    with pytest.raises(prep_paper.PrepFetchError, match="declares pmcid"):
        prep_paper.fetch_article_xml(PMCID)

    # 4) Empty mirror listing falls back to Europe PMC; missing title stays null; skips print on stderr
    epmc_xml = _make_jats_xml(cc_url="https://creativecommons.org/licenses/by-nc/4.0/", include_title=False)
    empty_listing = (
        f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        f"<Prefix>{PMCID}.</Prefix><IsTruncated>false</IsTruncated>"
        f"</ListBucketResult>"
    ).encode("utf-8")
    empty_fig_listing = b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"></ListBucketResult>'
    serve_http(
        {
            f"{paper_text.MIRROR}/?list-type=2&prefix={PMCID}.&delimiter=/": empty_listing,
            f"{paper_text.REST}/{PMCID}/fullTextXML": epmc_xml,
            f"{BASE}/?list-type=2&prefix=metadata/{PMCID}.&delimiter=/": empty_fig_listing,
        }
    )
    summary = prep_paper.prep_paper(
        PMCID,
        tmp_path / "scratch_epmc",
        skip_pr_check=True,
        epmc_licence_fn=lambda pid: "cc by-nc",
        fetch_supplement_zip_fn=lambda pid: _make_zip_bytes({"Table_S1.xlsx": b"data"}),
    )
    assert summary["source"] == paper_text.EPMC_SOURCE
    assert summary["metadata"]["title"] is None
    assert summary["metadata"]["licence"] == "CC-BY-NC-4.0"
    assert summary["metadata"]["access_status"] == "free_to_read_no_reuse"
    assert summary["figures"]["status"] == "refused"
    assert any(e["stage"] == "figures" for e in summary["exclusions"])
    assert any(e["stage"] == "pr_check" for e in summary["exclusions"])
    draft = yaml.load((tmp_path / "scratch_epmc" / PMCID / "paper_draft.yaml").read_text(encoding="utf-8"), Loader=BoundedSafeLoader)
    assert draft["title"] is None

    err_buf = io.StringIO()
    prep_paper.emit_cli_notices(summary, err_buf)
    err_text = err_buf.getvalue().lower()
    assert "skipped/excluded" in err_text
    assert "pr_check" in err_text
    assert "figures" in err_text


def test_write_paper_yaml_non_overwrite_summary_preserved_and_race_safe(
    tmp_path: Path,
    serve_http: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    xml = _make_jats_xml()
    serve_http(_mirror_replies(xml))
    papers_root = tmp_path / "papers"
    papers_root.mkdir()

    summary = prep_paper.prep_paper(
        PMCID,
        tmp_path / "scratch1",
        papers_root=papers_root,
        skip_pr_check=True,
        write_paper_yaml=True,
        convert_webp_fn=_stub_webp_converter,
        fetch_supplement_zip_fn=lambda pid: _make_zip_bytes({"Table_S1.xlsx": b"data"}),
    )
    target = papers_root / PMCID[:7] / PMCID / "paper.yaml"
    assert target.is_file()
    assert summary["paths"]["paper_yaml"] == str(target)

    # Hand-edit paper.yaml and verify a second run refuses without overwriting AND still leaves prep_summary.json (F14)
    sentinel = 'schema_version: "0.4"\n# hand-edited sentinel\n'
    target.write_text(sentinel, encoding="utf-8")
    with pytest.raises(prep_paper.PrepRefusedError, match="refusing to overwrite"):
        prep_paper.prep_paper(
            PMCID,
            tmp_path / "scratch2",
            papers_root=papers_root,
            skip_pr_check=True,
            write_paper_yaml=True,
            convert_webp_fn=_stub_webp_converter,
            fetch_supplement_zip_fn=lambda pid: _make_zip_bytes({"Table_S1.xlsx": b"data"}),
        )
    assert target.read_text(encoding="utf-8") == sentinel
    assert (tmp_path / "scratch2" / PMCID / "prep_summary.json").is_file()

    # Race check: even if file appears between lexists() and open(..., "x"), existing file is never overwritten
    race_papers = tmp_path / "race_papers"
    race_target = race_papers / PMCID[:7] / PMCID / "paper.yaml"
    race_target.parent.mkdir(parents=True)
    race_target.write_text(sentinel, encoding="utf-8")
    monkeypatch.setattr(prep_paper.os.path, "lexists", lambda p: False)
    with pytest.raises(prep_paper.PrepRefusedError, match="refusing to overwrite"):
        prep_paper.write_paper_yaml_if_absent(PMCID, race_papers, 'schema_version: "0.4"\n')
    assert race_target.read_text(encoding="utf-8") == sentinel


def test_write_paper_yaml_unlinks_partial_file_on_write_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    papers_root = tmp_path / "papers"
    papers_root.mkdir()
    target = papers_root / PMCID[:7] / PMCID / "paper.yaml"
    real_open = open

    class _FailingWriter:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __enter__(self) -> "_FailingWriter":
            return self

        def __exit__(self, *args: object) -> None:
            self._inner.close()

        def write(self, data: str) -> int:
            self._inner.write(data[:10])
            raise OSError("simulated disk full")

    def fake_open(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = real_open(path, mode, *args, **kwargs)
        if Path(path) == target and "x" in mode:
            return _FailingWriter(handle)
        return handle

    monkeypatch.setattr("builtins.open", fake_open)
    with pytest.raises(OSError, match="simulated disk full"):
        prep_paper.write_paper_yaml_if_absent(PMCID, papers_root, 'schema_version: "0.4"\n')
    assert not target.exists()


def test_explicit_error_reporting_stderr_clash_mirror_media_and_hostile_zips(
    tmp_path: Path,
    serve_http: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1) Case-insensitive .webp -> .png clash skips conversion without overwriting package PNG (F11)
    clash_xml = _make_jats_xml(fig_hrefs=("Fig1.webp", "fig1.png"))
    original_png = _make_png_bytes()
    serve_http(_mirror_replies(clash_xml, license_code="CC BY-NC", images={"Fig1.webp": _make_webp_bytes(), "fig1.png": original_png}))
    monkeypatch.setattr(prep_paper, "_query_prs_via_gh", lambda pid, repo: [])
    monkeypatch.setattr(
        data_tables,
        "fetch_epmc_supplement_zip",
        lambda pid: (_ for _ in ()).throw(data_tables.SourceVerificationUnavailable(f"Europe PMC returned HTTP 503 for {pid}")),
    )

    rc = main(["prep-paper", PMCID, "--out", str(tmp_path / "scratch_clash"), "--skip-pr-check", "--json"])
    assert rc == prep_paper.EXIT_INCOMPLETE == 5
    captured = capsys.readouterr()
    summary_clash = json.loads(captured.out)
    assert (tmp_path / "scratch_clash" / PMCID / "figures" / "fig1.png").read_bytes() == original_png
    assert any(e["stage"] == "figures_webp_convert" for e in summary_clash["exclusions"])
    assert any(e["stage"] == "supplements" for e in summary_clash["exclusions"])
    assert any(e["stage"] == "pr_check" for e in summary_clash["exclusions"])
    # Stderr reports skips AND non-reuse reading-only notice (B2)
    err = captured.err.lower()
    assert "skipped/excluded" in err
    assert "pr_check" in err
    assert "figures_webp_convert" in err
    assert "supplements" in err
    assert "does not permit reuse" in err

    # 2) Corrupt webp image triggers explicit webp->png failure reporting (both real ValueError and OSError paths)
    xml = _make_jats_xml()
    serve_http(_mirror_replies(xml, images={"fig1_plot.webp": b"not-a-valid-webp", "fig2_panel.png": _make_png_bytes()}))

    def failing_zip(pid: str) -> bytes:
        raise data_tables.SourceVerificationUnavailable(f"Europe PMC returned HTTP 503 for {pid}")

    # 2a) Real converter raises ValueError on b"not-a-valid-webp" -> caught, excluded, CLI exits 5
    rc_corrupt = main(["prep-paper", PMCID, "--out", str(tmp_path / "scratch_corrupt_real"), "--skip-pr-check", "--json"])
    assert rc_corrupt == 5
    corrupt_summary = json.loads(capsys.readouterr().out)
    assert corrupt_summary["figures"]["status"] == "partial"
    assert len(corrupt_summary["figures"]["failed_conversions"]) == 1
    assert "ValueError" in corrupt_summary["figures"]["failed_conversions"][0]["reason"]
    assert any(e["stage"] == "figures_webp_convert" for e in corrupt_summary["exclusions"])

    # 2b) OSError and subprocess.TimeoutExpired during conversion are also caught and recorded
    summary = prep_paper.prep_paper(
        PMCID,
        tmp_path / "scratch_partial",
        skip_pr_check=True,
        convert_webp_fn=lambda src, dst, stg: (_ for _ in ()).throw(OSError("corrupt webp stream")),
        fetch_supplement_zip_fn=failing_zip,
    )
    assert summary["figures"]["status"] == "partial"
    assert len(summary["figures"]["failed_conversions"]) == 1
    assert summary["figures"]["failed_conversions"][0]["source"] == "fig1_plot.webp"
    assert any("webp->png conversion failed" in w for w in summary["warnings"])
    assert summary["supplements"]["epmc_zip_status"] == "error"
    assert "503" in str(summary["supplements"]["error"])
    assert {"figures_webp_convert", "supplements", "pr_check"} == {e["stage"] for e in summary["exclusions"]}

    timeout_figs, timeout_warnings, timeout_excl = prep_paper.stage_figures(
        PMCID,
        tmp_path / "scratch_timeout" / PMCID / "figures",
        tmp_path / "scratch_timeout" / PMCID,
        convert_webp_fn=lambda src, dst, stg: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd="dwebp", timeout=30)),
    )
    assert timeout_figs["status"] == "partial"
    assert any("TimeoutExpired" in fc["reason"] for fc in timeout_figs["failed_conversions"])
    assert any("webp->png conversion failed" in w for w in timeout_warnings)
    assert any(e["stage"] == "figures_webp_convert" for e in timeout_excl)

    # 2b) Full FigureError outage is recorded in summary and exclusions (N3)
    summary_fig_err = prep_paper.prep_paper(
        PMCID,
        tmp_path / "scratch_fig_err",
        skip_pr_check=True,
        fetch_figures_fn=lambda pid, out: (_ for _ in ()).throw(figures.FigureError("synthetic figure service outage")),
        fetch_supplement_zip_fn=failing_zip,
    )
    assert summary_fig_err["figures"]["status"] == "error"
    assert "synthetic figure service outage" in str(summary_fig_err["figures"]["error"])
    assert any(e["stage"] == "figures" for e in summary_fig_err["exclusions"])

    # 2c) supplementaryFiles 404 when XML names supplements is counted in exclusions (N13)
    notfound_payload, notfound_warnings, notfound_exclusions = prep_paper.probe_supplements(
        PMCID,
        xml,
        fetch_zip_fn=lambda pid: (_ for _ in ()).throw(data_tables.DataTableError(f"{pid} HTTP 404")),
    )
    assert notfound_payload["epmc_zip"]["status"] == "not_found"
    assert any("returned 404" in w for w in notfound_warnings)
    assert any(e["stage"] == "supplements" for e in notfound_exclusions)

    # 3) Non-DataTableError supplement failure (e.g. OSError / corrupt zip) is also recorded in exclusions
    err_payload, err_warnings, err_exclusions = prep_paper.probe_supplements(
        PMCID,
        xml,
        fetch_zip_fn=lambda pid: (_ for _ in ()).throw(OSError("connection reset")),
    )
    assert err_payload["epmc_zip"]["status"] == "error"
    assert any("supplements probe failed" in w for w in err_warnings)
    assert any(e["stage"] == "supplements" for e in err_exclusions)

    # 4) Malformed mirror media_urls is explicitly reported, never dropped silently (B3)
    bad_meta = {
        "pmcid": PMCID,
        "version": 2,
        "media_urls": [f"{PREFIX}Table_S1.xlsx?md5={'a' * 32}", f"s3://elsewhere/{PMCID}.2/bad.csv?md5={'b' * 32}"],
    }
    supp_payload, supp_warnings, supp_exclusions = prep_paper.probe_supplements(
        PMCID,
        xml,
        mirror_version=2,
        mirror_meta=bad_meta,
        figure_files=set(),
        fetch_zip_fn=lambda pid: _make_zip_bytes({"Table_S1.xlsx": b"ok"}),
    )
    assert supp_payload["mirror_non_figure_media"] == []
    assert supp_payload["mirror_media_error"] is not None
    assert any("mirror media_urls" in w for w in supp_warnings)
    assert any(e["stage"] == "mirror_media" for e in supp_exclusions)

    # 4) Hostile supplement ZIPs: path traversal, symlink member, member count cap, total uncompressed size cap
    traversal_zip = _make_zip_bytes({"../evil.txt": b"boom"})
    with pytest.raises(data_tables.HostileInputError):
        prep_paper._inspect_supplement_zip(traversal_zip, set())

    sym_buf = io.BytesIO()
    with zipfile.ZipFile(sym_buf, "w") as zf:
        zi = zipfile.ZipInfo("link.txt")
        zi.external_attr = 0o120777 << 16
        zf.writestr(zi, "target")
    with pytest.raises(data_tables.HostileInputError, match="symlink"):
        prep_paper._inspect_supplement_zip(sym_buf.getvalue(), set())

    many_members = {f"f{i}.txt": b"x" for i in range(data_tables.MAX_SUPPLEMENT_MEMBERS + 1)}
    with pytest.raises(data_tables.HostileInputError, match="exceeding cap"):
        prep_paper._inspect_supplement_zip(_make_zip_bytes(many_members), set())

    monkeypatch.setattr(data_tables, "MAX_SUPPLEMENT_TOTAL_BYTES", 5)
    with pytest.raises(data_tables.HostileInputError, match="uncompressed bytes"):
        prep_paper._inspect_supplement_zip(_make_zip_bytes({"big.txt": b"0123456789"}), set())


def test_webp_lossy_vp8_header_dimensions_and_signature(tmp_path: Path) -> None:
    # Lossy VP8 keyframe: RIFF + size + WEBP + "VP8 " + chunk_size + 3-byte frame tag + sync 9d 01 2a + LE16 width + LE16 height
    vp8_valid = (
        b"RIFF\x20\x00\x00\x00WEBP"
        b"VP8 \x14\x00\x00\x00"
        b"\x10\x00\x00"
        b"\x9d\x01\x2a"
        + struct.pack("<HH", 320, 240)
    )
    good = tmp_path / "lossy.webp"
    good.write_bytes(vp8_valid)
    assert prep_paper._read_webp_dimensions(good) == (320, 240)

    vp8_bad_sig = (
        b"RIFF\x20\x00\x00\x00WEBP"
        b"VP8 \x14\x00\x00\x00"
        b"\x10\x00\x00"
        b"\x00\x00\x00"
        + struct.pack("<HH", 320, 240)
    )
    bad = tmp_path / "lossy_bad.webp"
    bad.write_bytes(vp8_bad_sig)
    with pytest.raises(ValueError, match="invalid VP8 WebP keyframe header"):
        prep_paper._read_webp_dimensions(bad)


def test_deadline_handlers_enforce_header_timeout_and_preserve_tls_and_https_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) Direct _DeadlineRawSocket deadline check + settimeout propagation
    class _StubSock:
        def __init__(self) -> None:
            self.timeouts: list[float] = []

        def makefile(self, mode: str = "rb", buffering: int = 0) -> io.BytesIO:
            return io.BytesIO(b"abc")

        def settimeout(self, t: float) -> None:
            self.timeouts.append(t)

    expired_raw = data_tables._DeadlineRawSocket(_StubSock(), time.monotonic() - 1.0)
    with pytest.raises(TimeoutError, match="total deadline"):
        expired_raw.readinto(bytearray(4))

    stub_sock = _StubSock()
    live_raw = data_tables._DeadlineRawSocket(stub_sock, time.monotonic() + 2.5)
    buf = bytearray(3)
    assert live_raw.readinto(buf) == 3
    assert bytes(buf) == b"abc"
    assert len(stub_sock.timeouts) == 1 and 0 < stub_sock.timeouts[0] <= 2.5

    # 2) _DeadlineHTTPSHandler preserves TLS context (never unverified) and honours HTTPSHandler.https_open patches
    _, https_handler = data_tables._make_deadline_handlers(time.monotonic() + 5.0)
    captured_conn_args: list[dict[str, Any]] = []

    def spy_abstract_do_open(self: Any, http_class: Any, req: Any, **http_conn_args: Any) -> Any:
        captured_conn_args.append({"http_class": http_class, **http_conn_args})
        return urllib.response.addinfourl(io.BytesIO(b"ok"), email.message.Message(), req.full_url, 200)

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", spy_abstract_do_open)
    with https_handler.https_open(urllib.request.Request("https://example.invalid/test")) as resp:
        assert resp.read() == b"ok"
    assert len(captured_conn_args) == 1
    ctx = captured_conn_args[0].get("context")
    assert ctx is None or (isinstance(ctx, ssl.SSLContext) and ctx.verify_mode == ssl.CERT_REQUIRED)

    # Class-level HTTPSHandler.https_open monkeypatch (KAN-281 compatibility) answers fetch_epmc_supplement_zip without sockets
    seen_https_reqs: list[tuple[str, str | None]] = []

    def fake_https_open(self: Any, req: urllib.request.Request) -> Any:
        seen_https_reqs.append((req.full_url, req.get_header("User-agent")))
        resp = urllib.response.addinfourl(io.BytesIO(b"zip-payload"), email.message.Message(), req.full_url, 200)
        resp.msg = "OK"  # type: ignore[attr-defined]
        return resp

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", fake_https_open)
    assert data_tables.fetch_epmc_supplement_zip(PMCID) == b"zip-payload"
    assert seen_https_reqs == [(data_tables.epmc_supplement_uri(PMCID), data_tables.USER_AGENT)]

    # 3) Real loopback dripping-headers server proves total wall-clock deadline fires for both GitHub search & EPMC supplement
    monkeypatch.undo()
    monkeypatch.setattr(paper_text, "_mirror_versions", REAL_MIRROR_VERSIONS)

    def loopback_only_connect(self: socket.socket, address: Any) -> Any:
        host = address[0] if isinstance(address, tuple) and address else None
        if host not in ("127.0.0.1", "::1"):
            raise AssertionError(f"non-loopback connect refused: {address!r}")
        return REAL_SOCKET_CONNECT(self, address)

    def loopback_only_create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        host = address[0] if isinstance(address, tuple) and address else None
        if host not in ("127.0.0.1", "::1"):
            raise AssertionError(f"non-loopback create_connection refused: {address!r}")
        return REAL_CREATE_CONNECTION(address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", loopback_only_connect)
    monkeypatch.setattr(socket, "create_connection", loopback_only_create_connection)

    stop = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    srv.settimeout(0.2)
    port = srv.getsockname()[1]

    def _handle_conn(conn: socket.socket) -> None:
        try:
            conn.settimeout(0.5)
            try:
                conn.recv(4096)
            except OSError:
                pass
            for i in range(60):
                if stop.is_set():
                    break
                try:
                    conn.sendall(f"X-Drip-{i}: slow\r\n".encode("ascii") if i else b"HTTP/1.1 200 OK\r\n")
                except OSError:
                    break
                time.sleep(0.05)
        finally:
            conn.close()

    def drip_headers() -> None:
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=_handle_conn, args=(conn,), daemon=True).start()

    worker = threading.Thread(target=drip_headers, daemon=True)
    worker.start()
    try:
        monkeypatch.setattr(paper_search, "GITHUB_API", f"http://127.0.0.1:{port}")
        monkeypatch.setattr(prep_paper, "_PR_QUERY_TIMEOUT_S", 0.25)
        t0 = time.monotonic()
        with pytest.raises(RuntimeError, match="unreachable"):
            prep_paper._query_prs_via_github_api(PMCID, "example/repo")
        assert time.monotonic() - t0 < 1.2

        monkeypatch.setattr(data_tables, "epmc_supplement_uri", lambda pid: f"http://127.0.0.1:{port}/supp/{pid}")
        t1 = time.monotonic()
        with pytest.raises(data_tables.SourceVerificationUnavailable):
            data_tables.fetch_epmc_supplement_zip(PMCID, timeout=0.25)
        assert time.monotonic() - t1 < 1.5
    finally:
        stop.set()
        srv.close()
        worker.join(timeout=2.0)
