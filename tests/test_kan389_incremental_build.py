"""KAN-389: incremental build cache byte-identity, invalidation, fail-loud guards, and speedups."""

from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path
import shutil
import socket
import sqlite3
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(REPO_ROOT))

from a4b import _build_cache, map_sqlite, normaliser, reviews, site  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from conftest import write_paper_entry  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, SYNTH_GENE_A, SYNTH_GENE_B, with_synth_ot_registry  # noqa: E402
import web.build as web_build  # noqa: E402
import web.paper_pages as web_paper_pages  # noqa: E402
import web.site_data as web_site_data  # noqa: E402

DISEASE = SYNTH_DISEASE


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def views(views_dir_uncombined: Path) -> Path:
    return views_dir_uncombined


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_hashes(root: Path, *, ignore_names: set[str] | None = None) -> dict[str, str]:
    ignore = ignore_names or set()
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.name in ignore:
            continue
        rel = p.relative_to(root).as_posix()
        out[rel] = _sha256_file(p)
    return out


def test_add_edit_delete_incremental_matches_fresh_cold_byte_for_byte(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    d1 = write_paper_entry(
        papers_root, "PMC9100001", n_claims=2, contributor="fake_alice",
        title="FAKE Alpha Study", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A",
    )
    d2 = write_paper_entry(
        papers_root, "PMC9100002", n_claims=2, contributor="fake_bob",
        title="FAKE Beta Study", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B",
        dataset_ids=["FAKE_DS_1"],
    )
    d3 = write_paper_entry(
        papers_root, "PMC9100003", n_claims=1, contributor="fake_alice",
        title="FAKE Gamma Study", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A",
    )

    cache_dir = tmp_path / "build_cache"
    exp_cold_1 = tmp_path / "exp_cold_1"
    rel_cold_1 = tmp_path / "rel_cold_1"
    site_cold_1 = tmp_path / "site_cold_1"

    site.export_site_data([DISEASE], papers_root, views, exp_cold_1, reg=reg, cache_dir=cache_dir, release_dir=rel_cold_1)
    assert (cache_dir / _build_cache.BUILD_CACHE_FILENAME).is_file()
    web_build.build_first_slice(
        exp_cold_1, site_cold_1, repo_root=REPO_ROOT, built_at="2026-12-01T00:00:00Z",
        papers_root=papers_root, skip_git_history=True, cache_dir=cache_dir,
    )

    # Warm no-op run must not re-run read_entry or validate_entry_docs.
    def _forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("warm cache hit must not invoke read_entry/validate_entry_docs")

    monkeypatch.setattr(site, "read_entry", _forbid)
    monkeypatch.setattr(normaliser, "validate_entry_docs", _forbid)

    exp_warm = tmp_path / "exp_warm"
    rel_warm = tmp_path / "rel_warm"
    site_warm = tmp_path / "site_warm"
    site.export_site_data([DISEASE], papers_root, views, exp_warm, reg=reg, cache_dir=cache_dir, release_dir=rel_warm)
    web_build.build_first_slice(
        exp_warm, site_warm, repo_root=REPO_ROOT, built_at="2026-12-01T00:00:00Z",
        papers_root=papers_root, skip_git_history=True, cache_dir=cache_dir,
    )

    assert _tree_hashes(exp_warm) == _tree_hashes(exp_cold_1)
    assert _tree_hashes(rel_warm) == _tree_hashes(rel_cold_1)
    assert _tree_hashes(site_warm) == _tree_hashes(site_cold_1)

    # Mutate corpus: add PMC9100004, edit PMC9100001 title, delete PMC9100003.
    monkeypatch.undo()
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)

    write_paper_entry(
        papers_root, "PMC9100004", n_claims=2, contributor="fake_carol",
        title="FAKE Delta Study", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B",
        dataset_ids=["FAKE_DS_1"],
    )
    p1_text = (d1 / "paper.yaml").read_text(encoding="utf-8").replace("FAKE Alpha Study", "FAKE Alpha Study Updated")
    (d1 / "paper.yaml").write_text(p1_text, encoding="utf-8")
    shutil.rmtree(d3)
    assert d2.is_dir()

    read_calls: list[str] = []
    orig_read = site.read_entry

    def _track_read(entry_dir: Any, *args: Any, **kwargs: Any) -> Any:
        read_calls.append(Path(entry_dir).name)
        return orig_read(entry_dir, *args, **kwargs)

    monkeypatch.setattr(site, "read_entry", _track_read)

    exp_incr = tmp_path / "exp_incr"
    rel_incr = tmp_path / "rel_incr"
    site_incr = tmp_path / "site_incr"
    site.export_site_data([DISEASE], papers_root, views, exp_incr, reg=reg, cache_dir=cache_dir, release_dir=rel_incr)
    web_build.build_first_slice(
        exp_incr, site_incr, repo_root=REPO_ROOT, built_at="2026-12-01T00:00:00Z",
        papers_root=papers_root, skip_git_history=True, cache_dir=cache_dir,
    )
    # Only the edited and newly added entries should be re-read; unchanged PMC9100002 hits cache.
    assert sorted(read_calls) == ["PMC9100001", "PMC9100004"]

    # Fresh uncached cold rebuild of the mutated corpus must be 100% byte-identical.
    monkeypatch.undo()
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)

    exp_fresh = tmp_path / "exp_fresh"
    rel_fresh = tmp_path / "rel_fresh"
    site_fresh = tmp_path / "site_fresh"
    site.export_site_data([DISEASE], papers_root, views, exp_fresh, reg=reg, cache_dir=None, release_dir=rel_fresh)
    web_build.build_first_slice(
        exp_fresh, site_fresh, repo_root=REPO_ROOT, built_at="2026-12-01T00:00:00Z",
        papers_root=papers_root, skip_git_history=True, cache_dir=None,
    )

    assert _tree_hashes(exp_incr) == _tree_hashes(exp_fresh)
    assert _tree_hashes(rel_incr) == _tree_hashes(rel_fresh)
    assert _tree_hashes(site_incr) == _tree_hashes(site_fresh)

    # Confirm stale entry cache rows were pruned cleanly.
    with _build_cache.BuildCache(cache_dir) as bc:
        n_parsed = bc._conn.execute("SELECT COUNT(*) FROM parsed_entries").fetchone()[0]
        n_meta = bc._conn.execute("SELECT COUNT(*) FROM paper_meta").fetchone()[0]
        n_shards = bc._conn.execute("SELECT COUNT(*) FROM paper_shards").fetchone()[0]
    assert (n_parsed, n_meta, n_shards) == (3, 3, 3)


def test_build_cache_refuses_symlinks_and_corrupt_sqlite_loudly(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    real_dir = tmp_path / "real_cache"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym_cache"
    sym_dir.symlink_to(real_dir)

    with pytest.raises(ValueError, match="cache_dir"):
        _build_cache.BuildCache(sym_dir)

    # Symlinked SQLite DB file inside valid cache_dir is refused loudly.
    outside_db = tmp_path / "outside.sqlite"
    outside_db.write_bytes(b"")
    db_cache_dir = tmp_path / "db_sym_cache"
    db_cache_dir.mkdir()
    (db_cache_dir / _build_cache.BUILD_CACHE_FILENAME).symlink_to(outside_db)
    with pytest.raises(ValueError, match="symbolic link"):
        _build_cache.BuildCache(db_cache_dir)

    # Corrupt SQLite file fails loudly instead of silently ignoring corruption.
    corrupt_dir = tmp_path / "corrupt_cache"
    corrupt_dir.mkdir()
    (corrupt_dir / _build_cache.BUILD_CACHE_FILENAME).write_bytes(b"NOT A SQLITE DATABASE" * 20)
    papers_root = tmp_path / "papers"
    write_paper_entry(papers_root, "PMC9100010", contributor="fake_alice", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A")
    with pytest.raises(ValueError, match="corrupt build cache"):
        site.export_site_data([DISEASE], papers_root, views, tmp_path / "out_corrupt", reg=reg, cache_dir=corrupt_dir)


def test_build_cache_namespace_digest_invalidation_and_format_bump(tmp_path: Path) -> None:
    cache_dir = tmp_path / "ns_cache"
    with _build_cache.BuildCache(cache_dir) as bc:
        assert bc.ensure_namespace_digest("parsed_entries", "digest_v1") is False
        bc.put_json("parsed_entries", "k1", {"paper_id": "PMC1"})
        assert bc.get_json("parsed_entries", "k1") == {"paper_id": "PMC1"}
        assert bc.ensure_namespace_digest("parsed_entries", "digest_v1") is True
        assert bc.get_json("parsed_entries", "k1") == {"paper_id": "PMC1"}

        # Digest bump clears only that namespace.
        assert bc.ensure_namespace_digest("parsed_entries", "digest_v2") is False
        assert bc.get_json("parsed_entries", "k1") is None

        # Format version mismatch wipes cleanly on reopen.
        bc.put_json("paper_meta", "m1", {"depth": "Text"})
        bc._conn.execute("UPDATE meta SET value = 'old-format' WHERE key = 'format_version'")
        bc._conn.commit()

    with _build_cache.BuildCache(cache_dir) as bc:
        assert bc.get_json("paper_meta", "m1") is None


def test_web_paper_meta_and_shards_cache_hits_and_invalidation(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    d1 = write_paper_entry(
        papers_root, "PMC9100020", n_claims=2, contributor="fake_alice",
        title="FAKE Meta Test", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A",
    )
    cache_dir = tmp_path / "web_cache"
    exp_dir = tmp_path / "exp"
    site.export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg, cache_dir=cache_dir)
    export = web_site_data.load_checked_export(exp_dir, REPO_ROOT)

    meta_cold = web_site_data._load_papers_metadata(export, papers_root, REPO_ROOT, cache_dir=cache_dir)
    shards_cold = web_paper_pages.build_paper_shards(
        export, papers_root, github_repo="Harlan144/Agents4Bio", papers_meta=meta_cold, cache_dir=cache_dir
    )

    # On warm run, safe_yaml_load must not be called for unchanged paper metadata or shards.
    import a4b.schema_v02 as sv02

    def _no_yaml(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("warm web cache must not re-parse unchanged YAML")

    monkeypatch.setattr(sv02, "safe_yaml_load", _no_yaml)
    meta_warm = web_site_data._load_papers_metadata(export, papers_root, REPO_ROOT, cache_dir=cache_dir)
    shards_warm = web_paper_pages.build_paper_shards(
        export, papers_root, github_repo="Harlan144/Agents4Bio", papers_meta=meta_warm, cache_dir=cache_dir
    )
    assert meta_warm == meta_cold
    assert shards_warm == shards_cold

    # Modify paper.yaml -> cache misses and reflects updated title.
    monkeypatch.undo()
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    (d1 / "paper.yaml").write_text(
        (d1 / "paper.yaml").read_text(encoding="utf-8").replace("FAKE Meta Test", "FAKE Meta Test Revised"),
        encoding="utf-8",
    )
    shards_after = web_paper_pages.build_paper_shards(
        export, papers_root, github_repo="Harlan144/Agents4Bio", papers_meta=meta_warm, cache_dir=cache_dir
    )
    shard_key = web_paper_pages.paper_shard_key("PMC9100020")
    parsed_shard = json.loads(shards_after[f"papers/shards/{shard_key}.json"])
    assert parsed_shard["papers"]["PMC9100020"]["title"] == "FAKE Meta Test Revised"


def test_reviewer_agreement_reuses_first_filings_and_single_pass_gzip_matches(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Verify _reviewer_agreement reuses supplied first_filings instead of re-invoking review_file_changes.
    called = 0
    orig_rfc = reviews.review_file_changes

    def _count_rfc(*args: Any, **kwargs: Any) -> Any:
        nonlocal called
        called += 1
        return orig_rfc(*args, **kwargs)

    monkeypatch.setattr(reviews, "review_file_changes", _count_rfc)
    papers_root = tmp_path / "papers"
    d1 = write_paper_entry(papers_root, "PMC9100030", contributor="fake_alice", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A")
    ff = reviews._FirstFilings(papers_root, [d1 / "reviews" / "fake_bob.yaml", d1 / "reviews" / "fake_carol.yaml"])
    assert ff.docs is None
    rec = reviews._Accepted(
        d1 / "reviews" / "fake_bob.yaml", d1, "fake_alice",
        {"verdicts": [], "provenance": {"reviewer": "fake_bob", "reviewer_id": 1}},
        set(), set(), True, frozenset(), True,
    )
    rec2 = reviews._Accepted(
        d1 / "reviews" / "fake_carol.yaml", d1, "fake_alice",
        {"verdicts": [], "provenance": {"reviewer": "fake_carol", "reviewer_id": 2}},
        set(), set(), True, frozenset(), True,
    )
    # Build minimal doc attributes for _first_filing
    reviews._reviewer_agreement(papers_root, {(d1, ("", "")): [rec, rec2]}, first_filings=ff)
    assert called == 0

    # Verify single-pass sqlite + gzip output matches reference gzip.GzipFile byte-for-byte.
    exp_dir = tmp_path / "exp_gz"
    rel_dir = tmp_path / "rel_gz"
    site.export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg, release_dir=rel_dir)
    db_bytes = (rel_dir / map_sqlite.MAP_SQLITE_FILENAME).read_bytes()
    gz_bytes = (rel_dir / map_sqlite.MAP_SQLITE_GZ_FILENAME).read_bytes()
    import io

    ref_buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=ref_buf, compresslevel=6, mtime=0) as gz:
        gz.write(db_bytes)
    assert gz_bytes == ref_buf.getvalue()
    meta = json.loads((rel_dir / map_sqlite.MAP_RELEASE_META_FILENAME).read_text(encoding="utf-8"))
    assert meta["sha256"] == hashlib.sha256(db_bytes).hexdigest()
    assert meta["gz_sha256"] == hashlib.sha256(gz_bytes).hexdigest()

    # Schema indexes match _create_schema identically.
    conn = sqlite3.connect(rel_dir / map_sqlite.MAP_SQLITE_FILENAME)
    actual_idx = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL")}
    conn.close()
    ref_conn = sqlite3.connect(":memory:")
    map_sqlite._create_schema(ref_conn)
    expected_idx = {r[0] for r in ref_conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL")}
    ref_conn.close()
    assert actual_idx == expected_idx


def test_verification_state_cache_hits_and_invalidates_on_change(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    from a4b import claims_hash, verification

    papers_root = tmp_path / "papers"
    d1 = write_paper_entry(
        papers_root, "PMC9100040", n_claims=2, contributor="fake_alice",
        gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A",
    )
    vdir = tmp_path / "trusted_verifications"
    vdir.mkdir()
    verification.write_claim_verifications(
        d1,
        vdir,
        {"PMC9100040.c01": "machine_verified", "PMC9100040.c02": "unverified"},
        text_source="fake_source",
        paper_source="PMC9100040",
        identity="fake-verifier",
    )

    cache_dir = tmp_path / "verif_cache"
    entry = {"paper_id": "PMC9100040", "dir": str(d1), "claims": [{"claim_id": "PMC9100040.c01"}, {"claim_id": "PMC9100040.c02"}]}
    res1 = verification.resolve_papers_verification_statuses(
        papers_root, [entry], verifications_dir=vdir, repo_root=REPO_ROOT, access_statuses={"PMC9100040": "open_access_reuse"},
        cache_dir=cache_dir,
    )
    assert res1["PMC9100040.c01"] == "machine_verified"
    assert res1["PMC9100040.c02"] == "unverified"

    # Warm hit must not call check_claim_verifications or claims_content_sha256.
    def _forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("warm verif cache hit must not re-validate verification JSON or re-hash claims.yaml")

    monkeypatch.setattr(verification, "check_claim_verifications", _forbid)
    monkeypatch.setattr(claims_hash, "claims_content_sha256", _forbid)
    res2 = verification.resolve_papers_verification_statuses(
        papers_root, [entry], verifications_dir=vdir, repo_root=REPO_ROOT, access_statuses={"PMC9100040": "open_access_reuse"},
        cache_dir=cache_dir,
    )
    assert res2 == res1

    # Editing claims.yaml invalidates cache and fails closed to unverified.
    monkeypatch.undo()
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    (d1 / "claims.yaml").write_text(
        (d1 / "claims.yaml").read_text(encoding="utf-8").replace("increase", "decrease"),
        encoding="utf-8",
    )
    res3 = verification.resolve_papers_verification_statuses(
        papers_root, [entry], verifications_dir=vdir, repo_root=REPO_ROOT, access_statuses={"PMC9100040": "open_access_reuse"},
        cache_dir=cache_dir,
    )
    assert res3["PMC9100040.c01"] == "unverified"

    # Verify claims_hashes table is populated cleanly by export_site_data.
    exp_dir = tmp_path / "exp_ch"
    site.export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg, cache_dir=cache_dir)
    with _build_cache.BuildCache(cache_dir) as bc:
        assert bc._conn.execute("SELECT COUNT(*) FROM verif_state").fetchone()[0] >= 1


def test_b1a_paper_meta_does_not_serve_stale_in_export_papers(tmp_path: Path) -> None:
    entry = tmp_path / "papers" / "PMC1" / "PMC100"
    entry.mkdir(parents=True)
    (entry / "paper.yaml").write_text(
        "paper_id: PMC100\ntitle: T\nprovenance:\n  contributor: fake_a\n  agent: Claude Code\n  model: claude-opus-4\n",
        encoding="utf-8",
    )
    (entry / "claims.yaml").write_text("claims:\n- claim_id: c1\n  rests_on: text\n", encoding="utf-8")
    prof = {"contributors": [{"contributor": "fake_a", "entries": [{"paper_id": "PMC100", "entry_rel": "papers/PMC1/PMC100"}]}]}
    listed = {"papers": [{"paper_id": "PMC100", "entry_rel": "papers/PMC1/PMC100", "contributor": "fake_a"}], "contributors": prof}
    unlisted = {"papers": [], "contributors": prof}
    cache = tmp_path / "cache"
    web_site_data._load_papers_metadata(listed, tmp_path / "papers", REPO_ROOT, cache_dir=cache)
    warm = web_site_data._load_papers_metadata(unlisted, tmp_path / "papers", REPO_ROOT, cache_dir=cache)["by_paper"]["PMC100"]
    cold = web_site_data._load_papers_metadata(unlisted, tmp_path / "papers", REPO_ROOT)["by_paper"]["PMC100"]
    assert warm == cold
    assert warm["in_export_papers"] is False


def test_b1b_git_first_commits_cache_invalidates_on_module_edit(tmp_path: Path) -> None:
    import os
    import subprocess

    snip = (
        "from pathlib import Path; import json, sys; "
        "from a4b._build_cache import collect_paper_first_commit_timestamps_cached as f; "
        "c = None if sys.argv[2] == '-' else sys.argv[2]; "
        "print(json.dumps(f(Path(sys.argv[1]), c)[0], sort_keys=True))"
    )
    repo = tmp_path / "repo"
    shutil.copytree(REPO_ROOT / "src", repo / "src", ignore=shutil.ignore_patterns("__pycache__"))
    (repo / "registry").mkdir()
    (repo / "registry" / "seed_terms.yaml").write_text("{}\n", encoding="utf-8")
    (repo / "schema").mkdir()
    corpus = tmp_path / "corpus"
    (corpus / "papers" / "PMC1" / "PMC100").mkdir(parents=True)
    (corpus / "papers" / "PMC1" / "PMC100" / "paper.yaml").write_text("paper_id: PMC100\n", encoding="utf-8")
    genv = {
        **os.environ,
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    for cmd in (
        ["init", "-q"],
        ["add", "-A"],
        ["-c", "user.name=t", "-c", "user.email=user@example.org", "commit", "-q", "-m", "a"],
    ):
        subprocess.run(["git", "-C", str(corpus), *cmd], check=True, env=genv)
    env = {**os.environ, "PYTHONPATH": str(repo / "src")}

    def _run(cache: str) -> dict[str, int]:
        out = subprocess.run(
            [sys.executable, "-c", snip, str(corpus / "papers"), cache],
            cwd=repo, env=env, capture_output=True, text=True, check=True,
        )
        return json.loads(out.stdout)

    cache = str(tmp_path / "cache")
    first = _run(cache)
    common = repo / "src" / "a4b" / "_common.py"
    text = common.read_text(encoding="utf-8")
    old = "                timestamps[key] = current_ts\n    return timestamps, True\n"
    assert text.count(old) == 1
    common.write_text(text.replace(old, "                timestamps[key] = current_ts + 1\n    return timestamps, True\n"), encoding="utf-8")
    warm, cold = _run(cache), _run("-")
    assert warm == cold
    assert warm != first


def test_b2_sqlite_leak_check_refuses_unc_path_in_context_columns(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    unc = "\\\\" + "fileserver" + "\\share\\" + "someone\\x"
    papers = tmp_path / "papers"
    entry = write_paper_entry(
        papers, "PMC9100050", n_claims=1, contributor="fake_alice",
        gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A",
    )
    exp = yaml.safe_load((entry / "experiments.yaml").read_text(encoding="utf-8"))
    exp["contexts"][0]["anatomy"] = [{"kind": "anatomy", "label": unc}]
    (entry / "experiments.yaml").write_text(yaml.safe_dump(exp, sort_keys=False, default_style='"'), encoding="utf-8")
    with pytest.raises(ValueError, match="leaked into"):
        site.export_site_data([DISEASE], papers, views, tmp_path / "exp_unc", reg=reg, release_dir=tmp_path / "rel_unc")


def test_n3_paper_meta_invalidates_on_non_yaml_reproduction_file(tmp_path: Path) -> None:
    from a4b.data_tables import reproduce_data_entry
    from test_kan199_data_depth_badge import _attach_data_yaml, _write_v03_paper

    papers = tmp_path / "papers"
    tsv = tmp_path / "TableS1.tsv"
    tsv.write_text("gene\tlog2FoldChange\tpvalue\tpadj\nTSC1\t1.50\t1e-6\t1e-4\n", encoding="utf-8")
    pdir = _write_v03_paper(papers, "PMC9100060", contributor="fakegamma", rests_on="both")
    _attach_data_yaml(pdir, "PMC9100060", tsv, contributor="fakegamma", contributor_id=1003)
    reproduce_data_entry(
        pdir, contributor="fakeverifier", contributor_id=1004, agent="claude-code",
        model="claude-opus-4-6", table_files={"TableS1_DE": tsv},
        feature_map={"TSC1": "ENSG00000165699"}, reproduced_at="2026-12-06T01:00:00Z",
    )
    rel = "papers/" + pdir.relative_to(papers).as_posix()
    export = {"papers": [{"paper_id": "PMC9100060", "entry_rel": rel, "contributor": "fakegamma"}]}
    cache = tmp_path / "cache"
    first = web_site_data._load_papers_metadata(export, papers, REPO_ROOT, cache_dir=cache)["by_paper"]["PMC9100060"]["depth"]
    assert first.endswith("(Reproduced)")
    (pdir / "reproductions" / "notes.txt").write_text("x\n", encoding="utf-8")
    warm = web_site_data._load_papers_metadata(export, papers, REPO_ROOT, cache_dir=cache)
    cold = web_site_data._load_papers_metadata(export, papers, REPO_ROOT)
    assert warm["by_paper"]["PMC9100060"]["depth"] == cold["by_paper"]["PMC9100060"]["depth"]
    assert warm["unreadable_entries"] == cold["unreadable_entries"]


def test_n4_claims_hashes_corrupt_entry_fails_loudly(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    import zlib

    papers = tmp_path / "papers"
    write_paper_entry(papers, "PMC9100070", contributor="fake_alice", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A")
    cache = tmp_path / "cache"
    site.export_site_data([DISEASE], papers, views, tmp_path / "exp_ok", reg=reg, cache_dir=cache)
    with _build_cache.BuildCache(cache) as bc:
        bc._conn.execute(
            "INSERT OR REPLACE INTO claims_hashes(key, payload) VALUES (?, ?)",
            ("bad_key", zlib.compress(b'"not-a-sha"')),
        )
        bc._conn.commit()
    with pytest.raises(ValueError, match="corrupt build cache entry claims_hashes"):
        site.export_site_data([DISEASE], papers, views, tmp_path / "exp_bad", reg=reg, cache_dir=cache)


def test_n6_busy_build_cache_reports_lock_not_corruption(tmp_path: Path) -> None:
    with _build_cache.BuildCache(tmp_path) as bc:
        bc.ensure_namespace_digest("parsed_entries", "a")
    hold = sqlite3.connect(tmp_path / _build_cache.BUILD_CACHE_FILENAME)
    hold.execute("BEGIN IMMEDIATE")
    hold.execute("INSERT INTO meta VALUES ('x', 'y')")
    try:
        with pytest.raises(ValueError) as exc_info:
            with _build_cache.BuildCache(tmp_path) as bc:
                bc.put_many_json("parsed_entries", [("k", {"a": 1})])
        msg = str(exc_info.value).lower()
        assert "corrupt" not in msg
        assert "locked" in msg or "busy" in msg
    finally:
        hold.rollback()
        hold.close()
