"""KAN-280: emit scratch sentences.tsv with precomputed sentence_sha256 and short_anchor during text caching."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import shutil
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import cli, paper_check_v02, paper_text  # noqa: E402
from a4b.grounding import (  # noqa: E402
    check_closed_access_grounding,
    normalize_text,
    sentence_locator,
    sentence_sha256,
    split_sentences,
)
from a4b.paper_text import (  # noqa: E402
    PaperTextError,
    SENTENCES_TSV_HEADER,
    fetch_open_access_record,
    fetch_open_access_text,
    format_sentences_tsv,
    jats_to_text,
    sentences_path,
    write_sentences_tsv,
)

VALID_ENTRY = REPO_ROOT / "tests" / "fixtures" / "kan152" / "valid_entry"
PMCID = "PMC0000280"
REAL_MIRROR_VERSIONS = paper_text._mirror_versions


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(paper_text, "PAUSE_SECONDS", 0)
    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)


def _parse_tsv(path: Path) -> tuple[str, list[dict[str, str]]]:
    raw = path.read_text(encoding="utf-8")
    assert raw.endswith("\n")
    lines = raw.splitlines()
    assert lines, "sentences TSV must have a header line"
    header = lines[0]
    assert header == SENTENCES_TSV_HEADER
    rows: list[dict[str, str]] = []
    for line in lines[1:]:
        parts = line.split("\t")
        assert len(parts) == 4, f"expected 4 tab-separated columns, got {len(parts)}: {line!r}"
        rows.append(
            {
                "sentence_index": parts[0],
                "short_anchor": parts[1],
                "sentence_sha256": parts[2],
                "text": parts[3],
            }
        )
    return header, rows


def _cli_locate(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sentence: str,
    *argv: str,
) -> tuple[int, str, str]:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(sentence.encode("utf-8")), encoding="utf-8"))
    code = cli.main(["sentence-locator", PMCID, *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _jats_article(body_xml: str, pmcid: str = PMCID) -> bytes:
    return (
        f'<article><front><article-meta><article-id pub-id-type="pmcid">{pmcid}</article-id>'
        f"</article-meta></front><body>{body_xml}</body></article>"
    ).encode("utf-8")


def _make_no_reuse_entry(tmp_path: Path, locators: dict[str, dict[str, str]], pmcid: str = PMCID) -> Path:
    folder = tmp_path / "entry"
    shutil.copytree(VALID_ENTRY, folder)
    docs = {
        name: yaml.safe_load((folder / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims")
    }
    for doc in docs.values():
        doc["schema_version"] = "0.4"
        doc["paper_id"] = pmcid
    docs["paper"].update(access_status="free_to_read_no_reuse", license="CC-BY-NC-4.0", pmcid=pmcid)
    for model in docs["experiments"]["models"]:
        model["models_disease"] = []
    for claim in docs["claims"]["claims"]:
        claim["locator"].pop("quote", None)
        cid = claim["claim_id"]
        if cid in locators:
            claim["locator"].update(locators[cid])
    for name, doc in docs.items():
        (folder / f"{name}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return folder


# 1. Exact parity across prose, XML table-boundary concatenations, abbreviations, and Unicode


COMPLEX_TEXT = (
    "# Fixture Study of Metabolic Markers\n\n"
    "## Results\n\n"
    "FAKE_GENE_1 expression rose 2 \u00b1 0.4 fold in treated\u00ad cohorts\u2014see \u201cpanel A\u201d.\n"
    "Patients recovered rapidly after surgery.Table 2Effect of GTE on body weight remained stable!\n"
    "As shown in Fig. 2 and Smith et al. (2024), FAKE_GENE_2 increased significantly?\n\n"
    "[Table 2]\n"
    "Gene\tFold change\tP value\n"
    "FAKE_GENE_1\t2.4\t0.001\n\n"
    "Higher FAKE_GENE_3 predicted\u200b fixture outcome B in every cohort.\n"
)


def test_sentences_tsv_parity_with_sentence_locator_and_grounding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(COMPLEX_TEXT, encoding="utf-8")
    tsv_file = tmp_path / "out" / f"{PMCID}.sentences.tsv"

    written = write_sentences_tsv(COMPLEX_TEXT, tsv_file)
    assert written == tsv_file.resolve()
    assert tsv_file.is_file() and not tsv_file.is_symlink()

    _, rows = _parse_tsv(tsv_file)
    expected_sentences = split_sentences(COMPLEX_TEXT)
    assert len(rows) == len(expected_sentences)
    assert [int(r["sentence_index"]) for r in rows] == list(range(1, len(rows) + 1))

    for row, orig_sent in zip(rows, expected_sentences):
        assert row["text"] == orig_sent
        assert "\t" not in row["text"] and "\r" not in row["text"] and "\n" not in row["text"]
        assert "\t" not in row["short_anchor"] and "\r" not in row["short_anchor"] and "\n" not in row["short_anchor"]

        # Exact parity with grounding.sentence_locator and check_closed_access_grounding
        loc = sentence_locator(row["text"], COMPLEX_TEXT)
        assert loc is not None
        assert row["sentence_sha256"] == loc["sentence_sha256"] == sentence_sha256(orig_sent)
        assert row["short_anchor"] == loc["short_anchor"]
        assert check_closed_access_grounding(row["sentence_sha256"], row["short_anchor"], COMPLEX_TEXT)

        # Exact parity with CLI `a4b sentence-locator --text`
        code, out, err = _cli_locate(monkeypatch, capsys, row["text"], "--text", str(text_file))
        assert code == 0 and err == ""
        cli_loc = yaml.safe_load(out)
        assert cli_loc == {
            "sentence_sha256": row["sentence_sha256"],
            "short_anchor": row["short_anchor"],
        }

    # Verify table-boundary concatenation stays intact as one sentence (no space after '.')
    concat_rows = [r for r in rows if "surgery.Table 2Effect of GTE" in r["text"]]
    assert len(concat_rows) == 1
    assert concat_rows[0]["text"] == "Patients recovered rapidly after surgery.Table 2Effect of GTE on body weight remained stable!"

    # Verify abbreviation splits match check_closed_access_grounding (`Fig.` and `et al.`)
    texts = [r["text"] for r in rows]
    assert "As shown in Fig." in texts
    assert "2 and Smith et al." in texts
    assert "(2024), FAKE_GENE_2 increased significantly?" in texts

    # Verify tab-separated table rows are single normalized sentences without raw tabs
    assert "Gene Fold change P value" in texts
    assert "FAKE_GENE_1 2.4 0.001" in texts


def test_jats_xml_boundary_concatenation_and_free_to_read_no_reuse_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    xml = _jats_article(
        "<sec><title>Results</title>"
        "<p>FAKE_GENE_1 RNA was higher in fixture disease A donors after surgery.Table 2Effect of GTE was neutral.</p>"
        "<p>As reported in Fig. 2 and Doe et al. (2025), FAKE_GENE_1 and FAKE_GENE_2 levels rose together.</p>"
        "<p>Fixture sign A marked fixture disease A in every cohort.</p>"
        "<p>Higher FAKE_GENE_3 predicted fixture outcome B.</p>"
        "</sec>"
    )
    monkeypatch.setattr(paper_text, "_http_get", lambda url: xml)
    cache = tmp_path / "cache"
    monkeypatch.setenv(paper_text.CACHE_ENV, str(cache))

    text, where = fetch_open_access_text(PMCID, cache)
    assert where == "fetched"
    assert text == jats_to_text(xml)

    tsv = sentences_path(PMCID, cache)
    assert tsv.is_file()
    _, rows = _parse_tsv(tsv)

    by_substring = {
        "K152.c01": next(r for r in rows if "surgery.Table 2Effect of GTE" in r["text"]),
        "K152.c02": next(r for r in rows if "(2025), FAKE_GENE_1 and FAKE_GENE_2" in r["text"]),
        "K152.c04": next(r for r in rows if "Fixture sign A marked" in r["text"]),
        "K152.c05": next(r for r in rows if "Higher FAKE_GENE_3 predicted" in r["text"]),
    }
    locators = {
        cid: {"sentence_sha256": row["sentence_sha256"], "short_anchor": row["short_anchor"]}
        for cid, row in by_substring.items()
    }
    entry = _make_no_reuse_entry(tmp_path, locators)
    out = paper_check_v02.check_entry(entry)
    assert out["result"] == "passed", out["errors"]
    assert out["text_source"] == "cache"
    assert out["sentences_tsv"] == str(tsv.resolve())


def test_format_sentences_tsv_sanitizes_control_whitespace_without_changing_hash() -> None:
    text = "First line\r\nwith\ttabs.\n\nSecond\tsentence\trow\n"
    formatted = format_sentences_tsv(text)
    lines = formatted.splitlines()
    assert lines[0] == SENTENCES_TSV_HEADER
    for line in lines[1:]:
        cols = line.split("\t")
        assert len(cols) == 4
        assert sentence_sha256(cols[3]) == cols[2]
        assert normalize_text(cols[3]) == cols[3]


# 2. Text caching lifecycle: mirror, Europe PMC, version updates, backfill, CLI contracts


def _s3_listing(pmcid: str, *versions: int) -> bytes:
    prefixes = "".join(f"<CommonPrefixes><Prefix>{pmcid}.{v}/</Prefix></CommonPrefixes>" for v in versions)
    return (
        '<?xml version="1.0" encoding="UTF-8"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        f"<Name>pmc-oa-opendata</Name><Prefix>{pmcid}.</Prefix><IsTruncated>false</IsTruncated>"
        f"{prefixes}</ListBucketResult>"
    ).encode("utf-8")


def _mirror_meta(pmcid: str, version: int, xml: bytes) -> bytes:
    return json.dumps(
        {
            "pmcid": pmcid,
            "version": version,
            "license_code": "CC BY",
            "xml_url": f"s3://pmc-oa-opendata/{pmcid}.{version}/{pmcid}.{version}.xml?md5={hashlib.md5(xml).hexdigest()}",
        }
    ).encode("utf-8")


def test_mirror_version_bump_updates_cached_sentences_tsv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(paper_text, "_mirror_versions", REAL_MIRROR_VERSIONS)
    xml_v1 = _jats_article("<sec><title>Results</title><p>Version one sentence alpha.</p></sec>")
    xml_v2 = _jats_article("<sec><title>Results</title><p>Version two sentence beta.</p></sec>")
    list_url = f"{paper_text.MIRROR}/?list-type=2&prefix={PMCID}.&delimiter=/"
    base1 = f"{paper_text.MIRROR}/{PMCID}.1/{PMCID}.1"
    base2 = f"{paper_text.MIRROR}/{PMCID}.2/{PMCID}.2"
    routes: dict[str, bytes] = {
        list_url: _s3_listing(PMCID, 1),
        f"{base1}.json": _mirror_meta(PMCID, 1, xml_v1),
        f"{base1}.xml": xml_v1,
    }
    monkeypatch.setattr(paper_text, "_http_get", lambda url: routes[url])

    cache = tmp_path / "cache"
    rec1 = fetch_open_access_record(PMCID, cache)
    assert rec1.source == f"pmc-mirror:{PMCID}.1"
    _, rows1 = _parse_tsv(sentences_path(PMCID, cache))
    assert any("Version one sentence alpha." == r["text"] for r in rows1)

    routes[list_url] = _s3_listing(PMCID, 1, 2)
    routes[f"{base2}.json"] = _mirror_meta(PMCID, 2, xml_v2)
    routes[f"{base2}.xml"] = xml_v2
    rec2 = fetch_open_access_record(PMCID, cache)
    assert rec2.source == f"pmc-mirror:{PMCID}.2"
    _, rows2 = _parse_tsv(sentences_path(PMCID, cache))
    assert any("Version two sentence beta." == r["text"] for r in rows2)
    assert not any("Version one sentence alpha." in r["text"] for r in rows2)


def test_legacy_cache_hit_backfills_missing_sentences_tsv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    sample_text = "## Results\n\nLegacy cached sentence one. Legacy cached sentence two.\n"
    paper_text.cache_path(PMCID, cache).write_text(sample_text, encoding="utf-8")
    paper_text.ids_path(PMCID, cache).write_text(json.dumps({"pmcid": PMCID}), encoding="utf-8")
    paper_text.source_path(PMCID, cache).write_text(paper_text.EPMC_SOURCE, encoding="utf-8")
    assert not sentences_path(PMCID, cache).exists()

    def refuse_http(url: str) -> bytes:
        raise AssertionError(f"unexpected network fetch on cache hit: {url}")

    monkeypatch.setattr(paper_text, "_http_get", refuse_http)
    rec = fetch_open_access_record(PMCID, cache)
    assert rec.where == "cache" and rec.text == sample_text
    tsv = sentences_path(PMCID, cache)
    assert tsv.is_file()
    _, rows = _parse_tsv(tsv)
    assert [r["text"] for r in rows] == ["## Results", "Legacy cached sentence one.", "Legacy cached sentence two."]


def test_cli_check_paper_and_sentence_locator_emit_sentences_tsv_without_breaking_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    xml = _jats_article(
        "<sec><title>Results</title>"
        "<p>FAKE_GENE_1 RNA was higher in fixture disease A donors than in fixture healthy donors.</p>"
        "<p>FAKE_GENE_1 and FAKE_GENE_2 levels rose together across fixture donors.</p>"
        "<p>Fixture sign A marked fixture disease A in every cohort.</p>"
        "<p>Higher FAKE_GENE_3 predicted fixture outcome B.</p>"
        "</sec>"
    )
    monkeypatch.setattr(paper_text, "_http_get", lambda url: xml)
    cache = tmp_path / "cache"
    monkeypatch.setenv(paper_text.CACHE_ENV, str(cache))

    # 1. `a4b sentence-locator` emits sentences.tsv and preserves exact YAML stdout / empty stderr
    sentence = "Higher FAKE_GENE_3 predicted fixture outcome B."
    code, out, err = _cli_locate(monkeypatch, capsys, sentence)
    assert code == 0 and err == ""
    loc = yaml.safe_load(out)
    assert sorted(loc) == ["sentence_sha256", "short_anchor"]
    tsv = sentences_path(PMCID, cache)
    assert tsv.is_file()
    _, rows = _parse_tsv(tsv)
    matched = [r for r in rows if r["text"] == sentence]
    assert len(matched) == 1
    assert matched[0]["sentence_sha256"] == loc["sentence_sha256"]
    assert matched[0]["short_anchor"] == loc["short_anchor"]

    # 2. `a4b check-paper` prints NOTE path in text mode and `sentences_tsv` in --json mode
    locators = {
        cid: {
            "sentence_sha256": row["sentence_sha256"],
            "short_anchor": row["short_anchor"],
        }
        for cid, needle in (
            ("K152.c01", "FAKE_GENE_1 RNA was higher"),
            ("K152.c02", "FAKE_GENE_1 and FAKE_GENE_2"),
            ("K152.c04", "Fixture sign A marked"),
            ("K152.c05", "Higher FAKE_GENE_3 predicted"),
        )
        for row in [next(r for r in rows if needle in r["text"])]
    }
    entry = _make_no_reuse_entry(tmp_path, locators)

    assert cli.main(["check-paper", str(entry)]) == 0
    text_lines = capsys.readouterr().out.splitlines()
    assert f"NOTE    sentences TSV cached at {tsv.resolve()}" in text_lines
    assert text_lines[-1].startswith("RESULT: passed")

    assert cli.main(["check-paper", str(entry), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["result"] == "passed"
    assert payload["sentences_tsv"] == str(tsv.resolve())

    # 3. Without A4B_TEXT_CACHE, check-paper omits NOTE and sentences_tsv
    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)
    assert cli.main(["check-paper", str(entry)]) == 0
    plain_lines = capsys.readouterr().out.splitlines()
    assert not any("sentences TSV" in line for line in plain_lines)
    assert cli.main(["check-paper", str(entry), "--json"]) == 0
    plain_payload = json.loads(capsys.readouterr().out)
    assert "sentences_tsv" not in plain_payload


# 3. Strict security boundary: git repo refusal & symlink refusal


def test_write_sentences_tsv_refuses_inside_git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Real repository root
    inside_real = REPO_ROOT / "tests" / "kan280_never_created.sentences.tsv"
    with pytest.raises(PaperTextError, match="inside a git working tree"):
        write_sentences_tsv("Hello world.", inside_real)
    assert not inside_real.exists()

    # Synthetic repo with .git directory and nested nonexistent folder
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    nested = repo / "sub" / "deep" / f"{PMCID}.sentences.tsv"
    with pytest.raises(PaperTextError, match="inside a git working tree"):
        write_sentences_tsv("Hello world.", nested)
    assert not (repo / "sub").exists()

    # Synthetic worktree repo with .git file
    wt = tmp_path / "worktree"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: /nowhere\n", encoding="utf-8")
    with pytest.raises(PaperTextError, match="inside a git working tree"):
        write_sentences_tsv("Hello world.", wt / f"{PMCID}.sentences.tsv")
    assert not (wt / f"{PMCID}.sentences.tsv").exists()

    # Relative path while inside a git repo
    (repo / "work").mkdir()
    monkeypatch.chdir(repo / "work")
    with pytest.raises(PaperTextError, match="inside a git working tree"):
        write_sentences_tsv("Hello world.", Path(f"{PMCID}.sentences.tsv"))
    assert list((repo / "work").iterdir()) == []


def test_write_sentences_tsv_refuses_symlinks_and_allows_non_repo_ancestor_symlinks(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    victim = real_dir / "victim.tsv"
    victim.write_text("untouched\n", encoding="utf-8")

    # 1. Target itself is a symlink to an existing file
    direct_link = tmp_path / f"{PMCID}.sentences.tsv"
    direct_link.symlink_to(victim)
    with pytest.raises(PaperTextError, match="symbolic link"):
        write_sentences_tsv("Hello world.", direct_link)
    assert victim.read_text(encoding="utf-8") == "untouched\n"
    assert direct_link.is_symlink()

    # 2. Target itself is a dangling symlink
    dangling = tmp_path / "dangling.sentences.tsv"
    dangling.symlink_to(real_dir / "does_not_exist.tsv")
    with pytest.raises(PaperTextError, match="symbolic link"):
        write_sentences_tsv("Hello world.", dangling)
    assert not (real_dir / "does_not_exist.tsv").exists()

    # 3. Ancestor directory symlink outside any git repo (as with /tmp -> /private/tmp on macOS) is allowed
    dir_link = tmp_path / "dir_link"
    dir_link.symlink_to(real_dir)
    written = write_sentences_tsv("Hello world.", dir_link / "nested" / f"{PMCID}.sentences.tsv")
    assert written == (real_dir / "nested" / f"{PMCID}.sentences.tsv").resolve()
    assert written.is_file() and not written.is_symlink()

    # 4. File-leaf symlink under an allowed ancestor symlink is still refused
    leaf_link = real_dir / "nested" / "leaf_link.sentences.tsv"
    leaf_link.symlink_to(victim)
    with pytest.raises(PaperTextError, match="symbolic link"):
        write_sentences_tsv("Hello world.", dir_link / "nested" / "leaf_link.sentences.tsv")
    assert victim.read_text(encoding="utf-8") == "untouched\n"

    # 5. Symlink pointing into a git repository is refused
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "sub").mkdir()
    repo_link = tmp_path / "repo_link"
    repo_link.symlink_to(repo / "sub")
    with pytest.raises(PaperTextError, match="inside a git working tree"):
        write_sentences_tsv("Hello world.", repo_link / f"{PMCID}.sentences.tsv")
    assert list((repo / "sub").iterdir()) == []


def test_cache_under_symlinked_parent_outside_git_succeeds_while_symlink_into_git_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    xml = _jats_article(
        "<sec><title>Results</title>"
        "<p>FAKE_GENE_1 RNA was higher in fixture disease A donors than in fixture healthy donors.</p>"
        "<p>FAKE_GENE_1 and FAKE_GENE_2 levels rose together across fixture donors.</p>"
        "<p>Fixture sign A marked fixture disease A in every cohort.</p>"
        "<p>Higher FAKE_GENE_3 predicted fixture outcome B.</p>"
        "</sec>"
    )
    monkeypatch.setattr(paper_text, "_http_get", lambda url: xml)

    real_parent = tmp_path / "private_tmp"
    real_parent.mkdir()
    sym_parent = tmp_path / "tmp_link"
    sym_parent.symlink_to(real_parent)
    cache_via_link = sym_parent / "a4b_cache"

    rec = fetch_open_access_record(PMCID, cache_via_link)
    assert rec.where == "fetched"
    tsv = sentences_path(PMCID, real_parent / "a4b_cache")
    assert tsv.is_file() and not tsv.is_symlink()

    _, rows = _parse_tsv(tsv)
    locators = {
        cid: {"sentence_sha256": row["sentence_sha256"], "short_anchor": row["short_anchor"]}
        for cid, needle in (
            ("K152.c01", "FAKE_GENE_1 RNA was higher"),
            ("K152.c02", "FAKE_GENE_1 and FAKE_GENE_2"),
            ("K152.c04", "Fixture sign A marked"),
            ("K152.c05", "Higher FAKE_GENE_3 predicted"),
        )
        for row in [next(r for r in rows if needle in r["text"])]
    }
    entry = _make_no_reuse_entry(tmp_path, locators)
    monkeypatch.setenv(paper_text.CACHE_ENV, str(cache_via_link))
    out = paper_check_v02.check_entry(entry)
    assert out["result"] == "passed", out["errors"]
    assert out["text_source"] == "cache"
    assert out["sentences_tsv"] == str(tsv.resolve())

    # Symlink parent resolving inside a git repo is still refused
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "sub").mkdir()
    repo_link = tmp_path / "repo_tmp_link"
    repo_link.symlink_to(repo / "sub")
    with pytest.raises(PaperTextError, match="inside a git working tree"):
        fetch_open_access_record(PMCID, repo_link / "a4b_cache")
    assert list((repo / "sub").iterdir()) == []


def test_stale_sentences_tsv_is_rewritten_on_cache_hit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    sample_text = "## Results\n\nCached sentence one. Cached sentence two.\n"
    paper_text.cache_path(PMCID, cache).write_text(sample_text, encoding="utf-8")
    paper_text.ids_path(PMCID, cache).write_text(json.dumps({"pmcid": PMCID}), encoding="utf-8")
    paper_text.source_path(PMCID, cache).write_text(paper_text.EPMC_SOURCE, encoding="utf-8")

    def refuse_http(url: str) -> bytes:
        raise AssertionError(f"unexpected network fetch on cache hit: {url}")

    monkeypatch.setattr(paper_text, "_http_get", refuse_http)
    tsv = sentences_path(PMCID, cache)

    # 1. Wrong header -> rewritten on cache hit
    tsv.write_text("idx\tanchor\tsha\tsentence\n1\told\tdeadbeef\tOld.\n", encoding="utf-8")
    rec1 = fetch_open_access_record(PMCID, cache)
    assert rec1.where == "cache"
    assert tsv.read_text(encoding="utf-8") == format_sentences_tsv(sample_text)

    # 2. Matching header but stale content -> rewritten on cache hit
    tsv.write_text(f"{SENTENCES_TSV_HEADER}\n1\tStale row\t{'0' * 64}\tStale row.\n", encoding="utf-8")
    rec2 = fetch_open_access_record(PMCID, cache)
    assert rec2.where == "cache"
    assert tsv.read_text(encoding="utf-8") == format_sentences_tsv(sample_text)


def test_cache_hit_warns_and_returns_cached_text_when_tsv_update_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    sample_text = "## Results\n\nCached clean sentence.\n"
    paper_text.cache_path(PMCID, cache).write_text(sample_text, encoding="utf-8")
    paper_text.ids_path(PMCID, cache).write_text(json.dumps({"pmcid": PMCID}), encoding="utf-8")
    paper_text.source_path(PMCID, cache).write_text(paper_text.EPMC_SOURCE, encoding="utf-8")
    monkeypatch.setattr(paper_text, "_http_get", lambda url: (_ for _ in ()).throw(AssertionError(url)))

    # 1. Non-fatal OSError during os.replace on cache hit
    def boom(*args: object, **kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(paper_text.os, "replace", boom)
    rec = fetch_open_access_record(PMCID, cache)
    assert rec.where == "cache" and rec.text == sample_text
    assert "warning: could not update" in capsys.readouterr().err
    assert not any(p.name.endswith(".tmp") for p in cache.iterdir())

    # 2. Planted symlink at .sentences.tsv on cache hit warns without touching victim and returns cached text
    monkeypatch.undo()
    monkeypatch.setattr(paper_text, "PAUSE_SECONDS", 0)
    monkeypatch.setattr(paper_text, "_mirror_versions", lambda pmcid: [])
    monkeypatch.setattr(paper_text, "_http_get", lambda url: (_ for _ in ()).throw(AssertionError(url)))
    victim = tmp_path / "victim.tsv"
    victim.write_text("untouched\n", encoding="utf-8")
    sentences_path(PMCID, cache).symlink_to(victim)
    rec2 = fetch_open_access_record(PMCID, cache)
    assert rec2.where == "cache" and rec2.text == sample_text
    assert "warning: could not update" in capsys.readouterr().err
    assert victim.read_text(encoding="utf-8") == "untouched\n"


def test_tilde_cache_dir_resolves_consistently_in_check_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    xml = _jats_article(
        "<sec><title>Results</title>"
        "<p>FAKE_GENE_1 RNA was higher in fixture disease A donors than in fixture healthy donors.</p>"
        "<p>FAKE_GENE_1 and FAKE_GENE_2 levels rose together across fixture donors.</p>"
        "<p>Fixture sign A marked fixture disease A in every cohort.</p>"
        "<p>Higher FAKE_GENE_3 predicted fixture outcome B.</p>"
        "</sec>"
    )
    monkeypatch.setattr(paper_text, "_http_get", lambda url: xml)
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    tilde_cache = "~" + "/a4b_cache"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv(paper_text.CACHE_ENV, tilde_cache)

    text, _ = fetch_open_access_text(PMCID, tilde_cache)
    tsv = sentences_path(PMCID, fake_home / "a4b_cache")
    assert tsv.is_file() and text
    _, rows = _parse_tsv(tsv)
    locators = {
        cid: {"sentence_sha256": row["sentence_sha256"], "short_anchor": row["short_anchor"]}
        for cid, needle in (
            ("K152.c01", "FAKE_GENE_1 RNA was higher"),
            ("K152.c02", "FAKE_GENE_1 and FAKE_GENE_2"),
            ("K152.c04", "Fixture sign A marked"),
            ("K152.c05", "Higher FAKE_GENE_3 predicted"),
        )
        for row in [next(r for r in rows if needle in r["text"])]
    }
    entry = _make_no_reuse_entry(tmp_path, locators)
    out = paper_check_v02.check_entry(entry)
    assert out["result"] == "passed", out["errors"]
    assert out["sentences_tsv"] == str(tsv.resolve())


def test_write_sentences_tsv_refuses_directory_and_blank_path(tmp_path: Path) -> None:
    folder = tmp_path / "existing_dir"
    folder.mkdir()
    with pytest.raises(PaperTextError, match="folder"):
        write_sentences_tsv("Hello world.", folder)
    with pytest.raises(PaperTextError, match="must not be empty"):
        write_sentences_tsv("Hello world.", "   ")


def test_fetch_refuses_planted_sentences_tsv_symlink_before_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fail_net(url: str) -> bytes:
        calls.append(url)
        raise AssertionError(f"network should not be called: {url}")

    monkeypatch.setattr(paper_text, "_http_get", fail_net)

    real_cache = tmp_path / "real_cache"
    real_cache.mkdir()
    victim = tmp_path / "victim.tsv"
    victim.write_text("untouched\n", encoding="utf-8")
    sentences_path(PMCID, real_cache).symlink_to(victim)
    with pytest.raises(PaperTextError, match="symbolic link"):
        fetch_open_access_record(PMCID, real_cache)
    assert calls == []
    assert victim.read_text(encoding="utf-8") == "untouched\n"


def test_write_sentences_tsv_is_atomic_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "out"
    tsv = out_dir / f"{PMCID}.sentences.tsv"
    write_sentences_tsv("Original sentence one.", tsv)
    before = tsv.read_text(encoding="utf-8")

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(paper_text.os, "replace", boom)
    with pytest.raises(PaperTextError, match="cannot be written"):
        write_sentences_tsv("Replacement sentence two.", tsv)

    assert tsv.read_text(encoding="utf-8") == before
    assert [p.name for p in out_dir.iterdir()] == [f"{PMCID}.sentences.tsv"]
