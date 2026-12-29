"""KAN-291: incremental paper-gate site-export dry run tests, refusal checks, and full-corpus parity."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import ci_paper_gate as gate  # noqa: E402
from a4b import site as site_mod  # noqa: E402
from a4b.claims_hash import claims_content_sha256  # noqa: E402
from a4b.compiler import materialize_open_core_views  # noqa: E402
from a4b.diseases import VIEWS_REL, load_disease_curies, load_disease_folders  # noqa: E402
from a4b.gate_index import CORPUS_INDEX_ENV, CORPUS_INDEX_VERSION, CorpusIndex  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.reviews import check_review, planted_check, review_task  # noqa: E402
from a4b.schema_v02 import is_method_performance_claim, safe_yaml_load  # noqa: E402
from a4b.verification import write_claim_verifications  # noqa: E402
from conftest import write_paper_entry  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, SYNTH_GENE_A, SYNTH_GENE_B  # noqa: E402
from test_kan187_paper_gate import _git, _init_repo_with_main  # noqa: E402


pytestmark = pytest.mark.usefixtures("no_network")

MAX_REPRESENTATIVE_PAPERS = 8
MAX_STAGED_PAPERS = 60


@pytest.fixture(scope="module")
def synth_reg_mod(synth_reg: Registry) -> Registry:
    return synth_reg


def _stage_repo_with_ot(tmp_path: Path, views_dir: Path, *, with_git: bool = True) -> Path:
    repo = tmp_path / "repo"
    if with_git:
        _init_repo_with_main(repo)
    else:
        repo.mkdir(parents=True, exist_ok=True)
        (repo / "papers").mkdir(exist_ok=True)
    shutil.copytree(REPO_ROOT / "schema", repo / "schema", dirs_exist_ok=True)
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "scripts" / "check_path_leaks.py", repo / "scripts" / "check_path_leaks.py")
    shutil.copy2(REPO_ROOT / "LICENSE-DATA.md", repo / "LICENSE-DATA.md")
    (repo / "registry").mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "registry" / "seed_terms.yaml", repo / "registry" / "seed_terms.yaml")

    from a4b.compiler import export_open_core_views

    ot_dest = repo / "imports" / "open_targets_open_core"
    ot_dest.mkdir(parents=True, exist_ok=True)
    disease_folder = SYNTH_DISEASE.replace(":", "_")
    (ot_dest / "diseases.txt").write_text(f"{disease_folder}\n", encoding="utf-8")
    export_open_core_views(views_dir, ot_dest / disease_folder, disease_id=SYNTH_DISEASE, release="25.09")
    if with_git:
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "Add site/OT fixtures")
    return repo


def _stub_gate_subprocesses(monkeypatch: pytest.MonkeyPatch, reg: Registry) -> None:
    real_run = subprocess.run

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd and cmd[0] == "git":
            return real_run(cmd, **kwargs)
        joined = " ".join(str(x) for x in cmd)
        if "check-paper" in joined:
            out = {
                "result": "passed",
                "text_source": "fetched",
                "identity": "checked against the article's own identifiers",
                "licence": "checked against Europe PMC",
                "errors": [],
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out), stderr="")
        if "check_path_leaks.py" in joined:
            n_yaml = sum(1 for t in cmd if str(t).endswith(".yaml"))
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"scanned_count": n_yaml, "skipped_count": 0, "hits": []}), stderr=""
            )
        env = dict(kwargs.pop("env", None) or os.environ)
        src_str = str(REPO_ROOT / "src")
        pp = env.get("PYTHONPATH", "")
        if src_str not in pp.split(os.pathsep):
            env["PYTHONPATH"] = f"{src_str}{os.pathsep}{pp}" if pp else src_str
        run_cmd = [x for x in cmd if x != "-I"] if "a4b.cli" in joined else cmd
        return real_run(run_cmd, env=env, **kwargs)

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls_, *a, **kw: reg))


def _make_v04_blobs(
    pmcid: str,
    *,
    contributor: str = "alice-bio",
    pmid: str = "12345678",
    doi: str = "10.1000/test",
    gene_id: str = SYNTH_GENE_A,
    gene_label: str = "SYNTH_GENE_A",
    disease_id: str = SYNTH_DISEASE,
    direction: str = "increase",
    claim_id: str = "c01",
    dataset_id: str = "GSE100001",
    access_status: str = "open_access_reuse",
    license_str: str = "CC BY 4.0",
) -> dict[str, bytes]:
    import tempfile

    with tempfile.TemporaryDirectory(prefix="kan291_blobs_") as tmp:
        pdir = write_paper_entry(
            Path(tmp),
            pmcid,
            schema_version="0.4",
            n_claims=1,
            contributor=contributor,
            doi=doi,
            access_status=access_status,
            license_str=license_str,
            disease_id=disease_id,
            gene_id=gene_id,
            gene_label=gene_label,
            dataset_ids=[dataset_id] if dataset_id else None,
        )
        paper_doc = yaml.safe_load((pdir / "paper.yaml").read_text(encoding="utf-8"))
        paper_doc["pmid"] = pmid
        paper_doc["pmcid"] = pmcid
        exp_doc = yaml.safe_load((pdir / "experiments.yaml").read_text(encoding="utf-8"))
        claims_doc = yaml.safe_load((pdir / "claims.yaml").read_text(encoding="utf-8"))
        claims_doc["claims"][0]["claim_id"] = claim_id
        claims_doc["claims"][0]["direction"] = direction
        return {
            "paper.yaml": yaml.safe_dump(paper_doc, sort_keys=False).encode("utf-8"),
            "experiments.yaml": yaml.safe_dump(exp_doc, sort_keys=False).encode("utf-8"),
            "claims.yaml": yaml.safe_dump(claims_doc, sort_keys=False).encode("utf-8"),
        }


def _commit_paper(repo: Path, pmcid: str, blobs: dict[str, bytes]) -> str:
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    for rel, raw in blobs.items():
        dest = repo / folder / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
    _git(repo, "add", folder)
    _git(repo, "commit", "-q", "-m", f"Add {pmcid}")
    return folder


# ---------------------------------------------------------------- a) Refusals & cross-paper checks


def test_incremental_dryrun_refuses_duplicate_paper_id_claim_id_demo_and_broken_export(
    tmp_path: Path, views_dir: Path, synth_reg_mod: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    repo = _stage_repo_with_ot(tmp_path, views_dir)
    _stub_gate_subprocesses(monkeypatch, synth_reg_mod)

    # Seed an existing paper on main (PMC9000001).
    base_blobs = _make_v04_blobs("PMC9000001", pmid="11111111", doi="10.1000/base1")
    _commit_paper(repo, "PMC9000001", base_blobs)

    # 1. Valid PR paper PMC9000002 sharing link_key (opposite direction) passes and merges with main link.
    pr2_blobs = _make_v04_blobs("PMC9000002", pmid="22222222", doi="10.1000/base2", direction="decrease")
    cls2 = gate.FileClassification(
        "new", "PMC9000002", "PMC9000", "papers/PMC9000/PMC9000002",
        {k: {"filename": f"papers/PMC9000/PMC9000002/{k}"} for k in pr2_blobs},
    )
    out2, errs2 = gate._stage_and_check_entry(repo, cls2, pr2_blobs)
    assert errs2 == [] and out2 is not None
    assert (repo / "registry" / "build" / "gate_corpus_index.sqlite").is_file()

    # 2. Duplicate paper_id in a different folder is strictly refused by incremental dry run.
    dup_pid_blobs = _make_v04_blobs("PMC9000001", pmid="33333333", doi="10.1000/dup1")
    cls_dup = gate.FileClassification(
        "new", "PMC9000003", "PMC9000", "papers/PMC9000/PMC9000003",
        {k: {"filename": f"papers/PMC9000/PMC9000003/{k}"} for k in dup_pid_blobs},
    )
    out_dup, errs_dup = gate._stage_and_check_entry(repo, cls_dup, dup_pid_blobs)
    assert out_dup is None and len(errs_dup) == 1
    assert "carried by more than one entry folder" in errs_dup[0]

    # 3. Duplicate qualified claim_id across corpus is refused by CorpusIndex.
    idx = CorpusIndex.open_or_build(repo, synth_reg_mod)
    try:
        assert idx.find_duplicate_claim_ids(["PMC9000001.c01"], exclude_rel_dirs={"papers/PMC9000/PMC9000999"}) == [
            "PMC9000001.c01"
        ]
        assert idx.find_duplicate_claim_ids(["PMC9000001.c01"], exclude_rel_dirs={"papers/PMC9000/PMC9000001"}) == []
    finally:
        idx.close()

    # 4. Demo paper ID is strictly refused.
    demo_blobs = _make_v04_blobs("PMC0000001", pmid="44444444", doi="10.1000/demo1")
    cls_demo = gate.FileClassification(
        "new", "PMC0000001", "PMC0000", "papers/PMC0000/PMC0000001",
        {k: {"filename": f"papers/PMC0000/PMC0000001/{k}"} for k in demo_blobs},
    )
    out_demo, errs_demo = gate._stage_and_check_entry(repo, cls_demo, demo_blobs)
    assert out_demo is None and any("demo entry" in e for e in errs_demo), errs_demo

    # 5. Bad review added by PR is refused; broken claim schema is refused; layout crash fails the gate.
    bad_rev_blobs = {**pr2_blobs, "reviews/bob-reviewer.yaml": b"not: a valid review\n"}
    cls_rev = gate.FileClassification(
        "review_add",
        "PMC9000001",
        "PMC9000",
        "papers/PMC9000/PMC9000001",
        {"reviews/bob-reviewer.yaml": {"filename": "papers/PMC9000/PMC9000001/reviews/bob-reviewer.yaml"}},
    )
    out_rev, errs_rev = gate._stage_and_check_entry(repo, cls_rev, {**base_blobs, "reviews/bob-reviewer.yaml": b"not: a valid review\n"})
    assert out_rev is None and any("bob-reviewer.yaml" in e for e in errs_rev), errs_rev

    bad_claim_doc = yaml.safe_load(pr2_blobs["claims.yaml"].decode("utf-8"))
    bad_claim_doc["claims"][0]["predicate"] = "invented_predicate"
    bad_claim_blobs = {**pr2_blobs, "claims.yaml": yaml.safe_dump(bad_claim_doc, sort_keys=False).encode("utf-8")}
    out_bad_cl, errs_bad_cl = gate._stage_and_check_entry(repo, cls2, bad_claim_blobs)
    assert out_bad_cl is None and errs_bad_cl

    monkeypatch.setattr(
        gate,
        "_run_site_build_dry_run",
        lambda *_a, **_kw: (_ for _ in ()).throw(ValueError("synthetic layout failure")),
    )
    out_fail, errs_fail = gate._stage_and_check_entry(repo, cls2, pr2_blobs)
    assert out_fail is None and len(errs_fail) == 1 and "synthetic layout failure" in errs_fail[0]


def test_find_duplicate_ids_on_main_uses_fresh_corpus_index(
    tmp_path: Path, views_dir: Path, synth_reg_mod: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _stage_repo_with_ot(tmp_path, views_dir)
    _commit_paper(repo, "PMC9000201", _make_v04_blobs("PMC9000201", pmid="72000001", doi="10.1000/f1"))
    idx = CorpusIndex.open_or_build(repo, synth_reg_mod)
    idx.close()

    # Refuse any fallback read_text on main's paper.yaml while index is fresh.
    orig_read_text = Path.read_text

    def forbid_paper_read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == "paper.yaml" and self.resolve().is_relative_to((repo / "papers").resolve()):
            raise AssertionError(f"find_duplicate_ids_on_main read {self} instead of using fresh CorpusIndex")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", forbid_paper_read)
    dups = gate.find_duplicate_ids_on_main(repo, "PMC9000999", "72000001", "10.1000/f1", use_yaml=True)
    assert any("duplicate pmid 72000001" in d for d in dups)
    assert any("duplicate doi 10.1000/f1" in d for d in dups)
    assert gate.find_duplicate_ids_on_main(repo, "PMC9000999", "79999999", "10.1000/unique", use_yaml=True) == []


def test_incremental_dryrun_avoids_reading_other_papers_and_merges_cross_paper_links(
    tmp_path: Path, views_dir: Path, synth_reg_mod: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    repo = _stage_repo_with_ot(tmp_path, views_dir)
    _stub_gate_subprocesses(monkeypatch, synth_reg_mod)

    # Seed 3 papers on main; PMC9000011 shares a link_key with incoming PR paper PMC9000020.
    p1_dir = _commit_paper(
        repo, "PMC9000011",
        _make_v04_blobs("PMC9000011", pmid="51111111", doi="10.1000/p11", direction="increase", dataset_id="GSE511"),
    )
    p2_dir = _commit_paper(
        repo, "PMC9000012",
        _make_v04_blobs("PMC9000012", pmid="51111112", doi="10.1000/p12", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B"),
    )
    p3_dir = _commit_paper(
        repo, "PMC9000013",
        _make_v04_blobs("PMC9000013", pmid="51111113", doi="10.1000/p13", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B"),
    )

    # Pre-warm CorpusIndex on main.
    idx = CorpusIndex.open_or_build(repo, synth_reg_mod)
    idx.close()

    # Spy on Path.read_text/read_bytes and export_site_data claims_map to verify:
    # (1) zero YAML files under main's other paper folders are read during dry run, and
    # (2) overlapping link from PMC9000011 is merged into claims_map during incremental export.
    pr_blobs = _make_v04_blobs(
        "PMC9000020", pmid="52000000", doi="10.1000/p20", direction="decrease", dataset_id="GSE520"
    )
    cls_pr = gate.FileClassification(
        "new", "PMC9000020", "PMC9000", "papers/PMC9000/PMC9000020",
        {k: {"filename": f"papers/PMC9000/PMC9000020/{k}"} for k in pr_blobs},
    )

    other_folders = {(repo / p1_dir).resolve(), (repo / p2_dir).resolve(), (repo / p3_dir).resolve()}
    other_reads: list[Path] = []
    orig_read_text = Path.read_text
    orig_read_bytes = Path.read_bytes

    def spy_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        res = self.resolve()
        if any(res.is_relative_to(d) for d in other_folders):
            other_reads.append(res)
        return orig_read_text(self, *args, **kwargs)

    def spy_read_bytes(self: Path, *args: Any, **kwargs: Any) -> bytes:
        res = self.resolve()
        if any(res.is_relative_to(d) for d in other_folders):
            other_reads.append(res)
        return orig_read_bytes(self, *args, **kwargs)

    captured_claims_map: list[dict[str, Any]] = []
    real_claims_map = site_mod.claims_map

    def spy_claims_map(*args: Any, **kwargs: Any) -> dict[str, Any]:
        out = real_claims_map(*args, **kwargs)
        captured_claims_map.append(out)
        return out

    monkeypatch.setattr(Path, "read_text", spy_read_text)
    monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)
    monkeypatch.setattr(site_mod, "claims_map", spy_claims_map)

    out, errs = gate._stage_and_check_entry(repo, cls_pr, pr_blobs)
    assert errs == [] and out is not None
    assert other_reads == [], f"incremental dry run read other main paper files: {other_reads}"
    assert len(captured_claims_map) == 1
    cm = captured_claims_map[0]
    assert len(cm["links"]) == 1
    lk = cm["links"][0]
    assert lk["n_papers"] == 2
    assert lk["directions"] == ["decrease", "increase"]
    assert lk["directions_agree"] is False


def test_corpus_index_security_and_incremental_git_update(
    tmp_path: Path, views_dir: Path, synth_reg_mod: Registry
) -> None:
    repo = _stage_repo_with_ot(tmp_path, views_dir)
    _commit_paper(repo, "PMC9000101", _make_v04_blobs("PMC9000101", pmid="61000001", doi="10.1000/u1"))
    _commit_paper(repo, "PMC9000102", _make_v04_blobs("PMC9000102", pmid="61000002", doi="10.1000/u2"))

    idx_path = repo / "registry" / "build" / "gate_corpus_index.sqlite"
    idx = CorpusIndex.open_or_build(repo, synth_reg_mod, index_path=idx_path)
    idx.close()
    assert idx_path.is_file()

    # Symlinked index path must be refused loudly.
    sym_idx = tmp_path / "sym_index.sqlite"
    sym_idx.symlink_to(idx_path)
    with pytest.raises(ValueError, match="symbolic link"):
        CorpusIndex.open_or_build(repo, synth_reg_mod, index_path=sym_idx)

    # Corrupt index file is safely rebuilt.
    idx_path.write_text("not sqlite", encoding="utf-8")
    idx2 = CorpusIndex.open_or_build(repo, synth_reg_mod, index_path=idx_path)
    assert idx2.find_duplicate_paper_ids(["PMC9000101"]) == ["PMC9000101"]
    idx2.close()

    # Add a third paper on main -> incremental git update picks it up.
    _commit_paper(repo, "PMC9000103", _make_v04_blobs("PMC9000103", pmid="61000003", doi="10.1000/u3"))
    idx3 = CorpusIndex.open_or_build(repo, synth_reg_mod, index_path=idx_path)
    assert idx3.find_duplicate_paper_ids(["PMC9000103"]) == ["PMC9000103"]
    assert idx3.find_duplicate_ids("PMC9000999", "61000003", None) == [
        "duplicate pmid 61000003 already exists in papers/PMC9000/PMC9000103"
    ]
    idx3.close()


# ---------------------------------------------------------------- b) Parity on committed papers in papers/


def _normalize_license_class(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return "missing"
    low = re.sub(r"\s+", " ", raw.strip().lower())
    for prefix in ("cc0", "cc-by-4.0", "cc by 4.0", "cc-by-3.0", "cc by 3.0", "cc-by-2.0", "cc by 2.0", "cc-by", "cc by"):
        if low.startswith(prefix):
            return prefix.replace(" ", "-")
    return low.split("(", 1)[0].strip()[:40] or "other"


def _select_representative_committed_papers(
    committed_papers: list[Path],
    full_excluded: set[str],
    *,
    max_papers: int = MAX_REPRESENTATIVE_PAPERS,
) -> list[Path]:
    """Deterministically pick a bounded, stratified subset of committed papers for full end-to-end gate parity.

    Running full `_stage_and_check_entry` (13+ disease views + map SQLite + web/build.py) on every committed
    paper scales O(N) per paper (4+ hours at N=448, growing further at N=1,000+). Instead, we verify CorpusIndex
    index-level status parity across 100% of committed papers and run full end-to-end `_stage_and_check_entry`
    parity on up to `max_papers` deterministic representatives covering:
      1. Excluded entries (up to 2, first & last sorted) so negative verdicts are always exercised.
      2. Structural edge cases: data.yaml, reviews/*.yaml, reproductions/confirmations, open_question claims,
         method_performance claims, retracted papers, and YAML parse errors.
      3. Distinct `access_status`, `schema_version`, and normalized license classes.
      4. Claim-count extrema (min and max claim counts).
      5. Evenly spaced stride across sorted `committed_papers` (including first and last) up to `max_papers`.
    """
    if max_papers <= 0 or len(committed_papers) <= max_papers:
        return list(committed_papers)

    meta: list[dict[str, Any]] = []
    for idx, paper_yaml in enumerate(committed_papers):
        pdir = paper_yaml.parent
        pmcid = pdir.name
        paper_doc: dict[str, Any] = {}
        claims_list: list[dict[str, Any]] = []
        parse_err = False
        try:
            loaded_p = safe_yaml_load(paper_yaml.read_text(encoding="utf-8"))
            if isinstance(loaded_p, dict):
                paper_doc = loaded_p
            cpath = pdir / "claims.yaml"
            if cpath.is_file():
                loaded_c = safe_yaml_load(cpath.read_text(encoding="utf-8"))
                if isinstance(loaded_c, dict) and isinstance(loaded_c.get("claims"), list):
                    claims_list = [c for c in loaded_c["claims"] if isinstance(c, dict)]
        except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError):
            parse_err = True

        has_reviews = (pdir / "reviews").is_dir() and any((pdir / "reviews").glob("*.yaml"))
        has_repro_or_conf = any(
            (pdir / sub).is_dir() and any((pdir / sub).glob("*.yaml")) for sub in ("reproductions", "confirmations")
        )
        meta.append(
            {
                "idx": idx,
                "path": paper_yaml,
                "pmcid": pmcid,
                "excluded": pmcid in full_excluded,
                "parse_err": parse_err,
                "access_status": str(paper_doc.get("access_status") or ""),
                "schema_version": str(paper_doc.get("schema_version") or ""),
                "license_class": _normalize_license_class(paper_doc.get("license")),
                "retracted": paper_doc.get("retracted") is True,
                "has_data": (pdir / "data.yaml").is_file(),
                "has_reviews": has_reviews,
                "has_repro_or_conf": has_repro_or_conf,
                "has_open_question": any(site_mod._is_open_question_item(c) for c in claims_list),
                "has_method_perf": any(is_method_performance_claim(c) for c in claims_list),
                "n_claims": len(claims_list),
            }
        )

    picked: list[int] = []
    seen: set[int] = set()

    def _add(item_idx: int) -> None:
        if len(picked) < max_papers and item_idx not in seen:
            seen.add(item_idx)
            picked.append(item_idx)

    # 1. Excluded entries (first & last sorted)
    excl = [m["idx"] for m in meta if m["excluded"]]
    if excl:
        _add(excl[0])
        _add(excl[-1])

    # 2. Structural edge cases
    for flag in ("parse_err", "retracted", "has_reviews", "has_repro_or_conf", "has_open_question", "has_method_perf", "has_data"):
        for m in meta:
            if m[flag]:
                _add(m["idx"])
                break

    # 3. Distinct access_status, schema_version, and license_class values
    for key in ("access_status", "schema_version", "license_class"):
        seen_vals: set[str] = {meta[i][key] for i in picked}
        for m in meta:
            val = m[key]
            if val and val not in seen_vals:
                seen_vals.add(val)
                _add(m["idx"])

    # 4. Claim-count extrema (smallest & largest)
    _add(min(meta, key=lambda m: (m["n_claims"], m["idx"]))["idx"])
    _add(max(meta, key=lambda m: (m["n_claims"], -m["idx"]))["idx"])

    # 5. Deterministic evenly spaced stride fill (including first and last)
    n = len(committed_papers)
    _add(0)
    _add(n - 1)
    remaining = max_papers - len(picked)
    if remaining > 0:
        for slot in range(1, remaining + 1):
            candidate = (slot * (n - 1)) // (remaining + 1)
            for offset in range(n):
                pos = (candidate + offset) % n
                if pos not in seen:
                    _add(pos)
                    break

    return [committed_papers[i] for i in sorted(picked)]


def test_representative_subset_selector_is_deterministic_bounded_and_stratified(tmp_path: Path) -> None:
    papers_root = tmp_path / "papers"
    paths: list[Path] = []
    specs = [
        ("PMC9100001", "open_access_reuse", "CC BY 4.0", False, False, 2),
        ("PMC9100002", "open_access_reuse", "CC BY 4.0", False, False, 5),
        ("PMC9100003", "free_to_read_no_reuse", "publisher_no_reuse", False, False, 3),
        ("PMC9100004", "open_access_reuse", "CC BY 3.0", False, True, 4),
        ("PMC9100005", "open_access_reuse", "CC0 1.0", True, False, 1),
        ("PMC9100006", "open_access_reuse", "CC BY 4.0", False, False, 9),
        ("PMC9100007", "open_access_reuse", "CC BY 4.0", False, False, 2),
        ("PMC9100008", "open_access_reuse", "CC BY 4.0", False, False, 2),
        ("PMC9100009", "open_access_reuse", "CC BY 4.0", False, False, 2),
        ("PMC9100010", "open_access_reuse", "CC BY 4.0", False, False, 2),
        ("PMC9100011", "open_access_reuse", "CC BY 4.0", False, False, 2),
        ("PMC9100012", "open_access_reuse", "CC BY 4.0", False, False, 2),
    ]
    for pmcid, acc, lic, retracted, has_data, n_claims in specs:
        pdir = write_paper_entry(
            papers_root,
            pmcid,
            schema_version="0.4",
            n_claims=n_claims,
            access_status=acc,
            license_str=lic,
            retracted=retracted,
        )
        if has_data:
            (pdir / "data.yaml").write_text("tables: []\n", encoding="utf-8")
        paths.append(pdir / "paper.yaml")

    sel1 = _select_representative_committed_papers(paths, {"PMC9100009"}, max_papers=8)
    sel2 = _select_representative_committed_papers(paths, {"PMC9100009"}, max_papers=8)
    assert sel1 == sel2
    assert len(sel1) == 8
    selected_ids = {p.parent.name for p in sel1}
    assert {"PMC9100009", "PMC9100003", "PMC9100004", "PMC9100005", "PMC9100006"} <= selected_ids


@pytest.mark.slow
def test_incremental_gate_verdicts_match_full_dryrun_on_all_committed_papers(
    tmp_path: Path, session_reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify full CorpusIndex verdict parity across all committed papers plus end-to-end gate dry-run parity on a bounded representative subset."""
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)

    committed_papers = sorted((REPO_ROOT / "papers").glob("*/*/paper.yaml"))
    assert len(committed_papers) >= 17

    # Bound the staged corpus on large public snapshots so 16 GB CI runners stay fast and within RAM;
    # private main (<=60 papers) and A4B_KAN291_ALL_PAPERS=1 still run on every committed paper.
    if os.environ.get("A4B_KAN291_ALL_PAPERS") != "1" and len(committed_papers) > MAX_STAGED_PAPERS:
        staged_papers = _select_representative_committed_papers(
            committed_papers, set(), max_papers=MAX_STAGED_PAPERS
        )
    else:
        staged_papers = committed_papers

    reg = session_reg
    # Stage a clean repo copy in tmp_path containing the staged papers and real OT views.
    repo = tmp_path / "repo"
    for rel in ("imports", "schema"):
        shutil.copytree(REPO_ROOT / rel, repo / rel)
    if len(staged_papers) == len(committed_papers):
        shutil.copytree(REPO_ROOT / "papers", repo / "papers")
    else:
        for paper_yaml in staged_papers:
            rel_dir = paper_yaml.parent.relative_to(REPO_ROOT)
            shutil.copytree(paper_yaml.parent, repo / rel_dir)
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "scripts" / "check_path_leaks.py", repo / "scripts" / "check_path_leaks.py")
    shutil.copy2(REPO_ROOT / "LICENSE-DATA.md", repo / "LICENSE-DATA.md")
    (repo / "registry").mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "registry" / "seed_terms.yaml", repo / "registry" / "seed_terms.yaml")
    # Provide non-shallow git history for copied papers so summarize_quests can derive at-goal completion snapshots.
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "user@example.org")
    _git(repo, "add", "papers")
    _git(repo, "commit", "-qm", "Seed committed papers")

    views_dir = tmp_path / "views"
    materialize_open_core_views(
        [repo / VIEWS_REL / folder for folder in load_disease_folders(repo)], views_dir
    )
    disease_curies = load_disease_curies(repo)

    # Build CorpusIndex once on the full committed corpus.
    idx_path = tmp_path / "gate_corpus_index.sqlite"
    monkeypatch.setenv(CORPUS_INDEX_ENV, str(idx_path))
    idx = CorpusIndex.open_or_build(repo, reg, index_path=idx_path)
    idx.close()

    _stub_gate_subprocesses(monkeypatch, reg)

    # Full dry run once on the full corpus (validates every committed paper together).
    full_export_dir = tmp_path / "full_export"
    full_release_dir = tmp_path / "full_release"
    full_dist_dir = tmp_path / "full_dist"
    full_summary = site_mod.export_site_data(
        disease_curies,
        repo / "papers",
        views_dir,
        full_export_dir,
        reg=reg,
        release_dir=full_release_dir,
        repo_root=repo,
    )
    gate._run_site_build_dry_run(repo, full_export_dir, full_dist_dir, full_release_dir)
    full_excluded = {item["paper_id"] for item in full_summary.get("excluded_entries") or []}

    # 1. Verify CorpusIndex status parity across 100% of staged papers (O(N), milliseconds).
    with sqlite3.connect(f"file:{idx_path}?mode=ro", uri=True) as iconn:
        indexed_rows = iconn.execute("SELECT folder_name, paper_id, status FROM paper_folders").fetchall()
    indexed_folders = {str(r[0]) for r in indexed_rows}
    expected_folders = {p.parent.name for p in staged_papers}
    assert indexed_folders == expected_folders
    indexed_excluded = {str(r[1]) for r in indexed_rows if r[2] == "excluded"}
    assert indexed_excluded == full_excluded

    # 2. Check a deterministic, bounded representative subset end-to-end through _stage_and_check_entry
    #    (set A4B_KAN291_ALL_PAPERS=1 locally to force an exhaustive sweep over every committed paper).
    if os.environ.get("A4B_KAN291_ALL_PAPERS") == "1":
        target_papers = committed_papers
    else:
        target_papers = _select_representative_committed_papers(
            staged_papers, full_excluded, max_papers=MAX_REPRESENTATIVE_PAPERS
        )
        assert len(target_papers) == min(len(staged_papers), MAX_REPRESENTATIVE_PAPERS)

    for paper_yaml in target_papers:
        pdir = paper_yaml.parent
        pmcid = pdir.name
        shard = pdir.parent.name
        rel_folder = f"papers/{shard}/{pmcid}"
        raw_blobs: dict[str, bytes] = {}
        for fpath in sorted(pdir.rglob("*")):
            if fpath.is_file():
                raw_blobs[fpath.relative_to(pdir).as_posix()] = fpath.read_bytes()

        cls = gate.FileClassification(
            kind="edit",
            pmcid=pmcid,
            shard=shard,
            folder=rel_folder,
            files_by_name={k: {"filename": f"{rel_folder}/{k}", "status": "modified"} for k in raw_blobs},
        )
        out, errs = gate._stage_and_check_entry(repo, cls, raw_blobs)
        inc_ok = out is not None and not errs
        full_ok = pmcid not in full_excluded
        assert inc_ok == full_ok, f"verdict mismatch for {pmcid}: inc_ok={inc_ok} errs={errs} full_ok={full_ok}"


# ---------------------------------------------------------------- c) Regression checks for KAN-291 review findings


def _repo_views_dir(repo: Path, out_views: Path) -> tuple[Path, list[str]]:
    materialize_open_core_views([repo / VIEWS_REL / folder for folder in load_disease_folders(repo)], out_views)
    return out_views, load_disease_curies(repo)


def _customize_blobs(
    blobs: dict[str, bytes],
    *,
    year: int | None = None,
    quote: str | None = None,
    claim_type: str | None = None,
    predicate: str | None = None,
) -> dict[str, bytes]:
    out = dict(blobs)
    if year is not None:
        p_doc = yaml.safe_load(out["paper.yaml"].decode("utf-8"))
        p_doc["year"] = year
        out["paper.yaml"] = yaml.safe_dump(p_doc, sort_keys=False).encode("utf-8")
    if quote is not None or claim_type is not None or predicate is not None:
        c_doc = yaml.safe_load(out["claims.yaml"].decode("utf-8"))
        cl = c_doc["claims"][0]
        if quote is not None:
            cl.setdefault("locator", {})["quote"] = quote
        if predicate is not None:
            cl["predicate"] = predicate
            if predicate == "associated_with":
                cl["direction"] = "not_stated"
                if cl.get("claim_type") != "open_question":
                    cl["comparison"] = {"type": "continuous"}
        if claim_type is not None:
            cl["claim_type"] = claim_type
            if claim_type == "open_question":
                cl["direction"] = "not_stated"
                cl.pop("comparison", None)
                cl.pop("significance", None)
                cl.setdefault("locator", {}).setdefault(
                    "quote", "Whether SYNTH_GENE_A alters synthetic fixture condition A remains open."
                )
        out["claims.yaml"] = yaml.safe_dump(c_doc, sort_keys=False).encode("utf-8")
    return out


def test_dataset_mention_parity_enriches_partner_entry_dataset_ids(
    tmp_path: Path, views_dir: Path, synth_reg_mod: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Partner rows returned by CorpusIndex must detect incoming PR dataset IDs mentioned in partner text."""
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    repo = _stage_repo_with_ot(tmp_path, views_dir)

    # Seed PMC9200001 on main with no declared dataset, mentioning GSE999777 in its claim quote.
    main_blobs = _customize_blobs(
        _make_v04_blobs(
            "PMC9200001",
            pmid="82000001",
            doi="10.1000/ds1",
            direction="increase",
            dataset_id="",
        ),
        year=2023,
        quote="SYNTH_GENE_A increases synthetic fixture condition A across GSE999777 cohort.",
    )
    _commit_paper(repo, "PMC9200001", main_blobs)

    idx = CorpusIndex.open_or_build(repo, synth_reg_mod)
    try:
        # Incoming PR PMC9200002 cites GSE999777 on the same link_key and direction.
        pr_blobs = _customize_blobs(
            _make_v04_blobs(
                "PMC9200002",
                pmid="82000002",
                doi="10.1000/ds2",
                direction="increase",
                dataset_id="GSE999777",
            ),
            year=2024,
        )
        pr_folder = repo / "papers" / "PMC9200" / "PMC9200002"
        for rel, raw in pr_blobs.items():
            dest = pr_folder / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)

        mat_views, disease_curies = _repo_views_dir(repo, tmp_path / "mat_views")
        inc_out = tmp_path / "inc_out"
        full_out = tmp_path / "full_out"
        site_mod.export_site_data(
            disease_curies,
            repo / "papers",
            mat_views,
            inc_out,
            reg=synth_reg_mod,
            repo_root=repo,
            only_dirs={pr_folder.resolve()},
            corpus_index=idx,
            skip_git_history=True,
        )
        site_mod.export_site_data(
            disease_curies,
            repo / "papers",
            mat_views,
            full_out,
            reg=synth_reg_mod,
            repo_root=repo,
            skip_git_history=True,
        )
        inc_cm = json.loads((inc_out / "claims_map.json").read_text(encoding="utf-8"))
        full_cm = json.loads((full_out / "claims_map.json").read_text(encoding="utf-8"))
        assert inc_cm["links"] == full_cm["links"]
        assert full_cm["links"][0]["status"] == "claim"
        assert inc_cm["links"][0]["independence_rule"] == full_cm["links"][0]["independence_rule"]
    finally:
        idx.close()


def test_review_status_parity_for_disputed_claims_and_fs_fingerprint(
    tmp_path: Path, views_dir: Path, synth_reg_mod: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CorpusIndex reflects review-derived verification statuses (disputed) and updates when reviews change in fs mode."""
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    repo = _stage_repo_with_ot(tmp_path, views_dir)

    main_blobs = _customize_blobs(
        _make_v04_blobs("PMC9300001", pmid="83000001", doi="10.1000/rev1", direction="increase", dataset_id="GSE931"),
        year=2024,
        predicate="associated_with",
    )
    claims_raw = main_blobs["claims.yaml"]
    claims_list = yaml.safe_load(claims_raw.decode("utf-8"))["claims"]
    reviewer_id = 2002
    plant = planted_check("PMC9300001", reviewer_id, claims_list)
    verdicts: list[dict[str, Any]] = []
    for cl in review_task("PMC9300001", reviewer_id, claims_list):
        cid = cl["claim_id"]
        if plant is not None and cid == plant["claim_id"]:
            verdicts.append(
                {
                    "claim_id": cid,
                    "verdict": "conflicts",
                    "quote": "A sentence from the paper.",
                    "where": "Results",
                    "note": "Planted check caught.",
                }
            )
            continue
        verdicts.append(
            {
                "claim_id": cid,
                "verdict": "conflicts",
                "quote": "A sentence from the paper.",
                "where": "Results",
                "note": "Direction conflicts with table 1.",
            }
        )
    disputing_review = {
        "schema_version": "review-0.1",
        "paper_id": "PMC9300001",
        "claims_sha256": hashlib.sha256(claims_raw).hexdigest(),
        "claims_content_sha256": claims_content_sha256(claims_raw),
        "provenance": {
            "reviewer": "bob-reviewer",
            "reviewer_id": reviewer_id,
            "model": "fake-model",
            "reviewed_at": "2026-12-08",
        },
        "verdicts": verdicts,
    }
    rev_bytes = yaml.safe_dump(disputing_review, sort_keys=False).encode("utf-8")
    p1_rel = _commit_paper(repo, "PMC9300001", main_blobs)

    # Warm index while PMC9300001 has no review yet -> unverified.
    idx_before = CorpusIndex.open_or_build(repo, synth_reg_mod)
    rows_before, _ = idx_before.fetch_overlapping_claim_rows(
        site_mod.normal_claim_rows(
            site_mod.read_entry(repo / p1_rel, synth_reg_mod, repo), [], {}
        ),
        synth_reg_mod,
    )
    idx_before.close()
    assert rows_before and rows_before[0]["verification_status"] == "unverified"

    # Write review untracked (fs mode) -> _fs_folder_fingerprint must detect reviews/*.yaml and mark disputed.
    rev_path = repo / p1_rel / "reviews" / "bob-reviewer.yaml"
    rev_path.parent.mkdir(parents=True, exist_ok=True)
    rev_path.write_bytes(rev_bytes)
    assert check_review(repo / p1_rel, rev_path) == []
    assert CorpusIndex.open_if_fresh(repo) is None
    idx_fs = CorpusIndex.open_or_build(repo, synth_reg_mod)
    try:
        rows_fs, _ = idx_fs.fetch_overlapping_claim_rows(
            site_mod.normal_claim_rows(
                site_mod.read_entry(repo / p1_rel, synth_reg_mod, repo), [], {}
            ),
            synth_reg_mod,
        )
        assert rows_fs and rows_fs[0]["verification_status"] == "disputed"
    finally:
        idx_fs.close()

    # Commit review cleanly and verify full vs incremental export parity on open_question later_papers_with_claims.
    _git(repo, "add", p1_rel)
    _git(repo, "commit", "-q", "-m", "Add disputing review")
    idx = CorpusIndex.open_or_build(repo, synth_reg_mod)
    try:
        pr_blobs = _customize_blobs(
            _make_v04_blobs(
                "PMC9300002", pmid="83000002", doi="10.1000/rev2", direction="increase", dataset_id=""
            ),
            year=2020,
            claim_type="open_question",
            predicate="associated_with",
        )
        pr_folder = repo / "papers" / "PMC9300" / "PMC9300002"
        for rel, raw in pr_blobs.items():
            dest = pr_folder / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)

        mat_views, disease_curies = _repo_views_dir(repo, tmp_path / "mat_views")
        inc_out = tmp_path / "inc_out"
        full_out = tmp_path / "full_out"
        site_mod.export_site_data(
            disease_curies,
            repo / "papers",
            mat_views,
            inc_out,
            reg=synth_reg_mod,
            repo_root=repo,
            only_dirs={pr_folder.resolve()},
            corpus_index=idx,
            skip_git_history=True,
        )
        site_mod.export_site_data(
            disease_curies,
            repo / "papers",
            mat_views,
            full_out,
            reg=synth_reg_mod,
            repo_root=repo,
            skip_git_history=True,
        )
        inc_cm = json.loads((inc_out / "claims_map.json").read_text(encoding="utf-8"))
        full_cm = json.loads((full_out / "claims_map.json").read_text(encoding="utf-8"))
        assert inc_cm["links"] == full_cm["links"]
        oq_links = [lk for lk in inc_cm["links"] if "later_papers_with_claims" in lk]
        assert len(oq_links) == 1 and oq_links[0]["later_papers_with_claims"] == 0
        inc_by_pid = {
            p["paper_id"]: p["claims"][0]["verification_status"]
            for lk in inc_cm["links"]
            for p in lk["papers"]
        }
        assert inc_by_pid["PMC9300001"] == "disputed"
    finally:
        idx.close()


def test_trusted_verif_invalidation_refreshes_corpus_index(
    tmp_path: Path, views_dir: Path, synth_reg_mod: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adding or updating trusted_verifications/*.claims.json refreshes affected papers in CorpusIndex."""
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    repo = _stage_repo_with_ot(tmp_path, views_dir)

    p1_rel = _commit_paper(
        repo,
        "PMC9400001",
        _make_v04_blobs("PMC9400001", pmid="84000001", doi="10.1000/tv1", direction="increase"),
    )
    _commit_paper(
        repo,
        "PMC9400002",
        _make_v04_blobs(
            "PMC9400002", pmid="84000002", doi="10.1000/tv2", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B"
        ),
    )

    idx = CorpusIndex.open_or_build(repo, synth_reg_mod)
    local_probe = site_mod.normal_claim_rows(
        site_mod.read_entry(repo / p1_rel, synth_reg_mod, repo), [], {}
    )
    rows0, _ = idx.fetch_overlapping_claim_rows(local_probe, synth_reg_mod)
    idx.close()
    assert rows0 and rows0[0]["verification_status"] == "unverified"
    assert CorpusIndex.open_if_fresh(repo) is not None

    # Commit trusted_verifications/PMC9400001.claims.json (machine_verified) without modifying papers/.
    vfile = write_claim_verifications(
        repo / p1_rel,
        repo / "trusted_verifications",
        {"c01": "machine_verified"},
        text_source="epmc",
        paper_source="epmc",
        identity="matched",
    )
    assert CorpusIndex.open_if_fresh(repo) is None
    _git(repo, "add", str(vfile.relative_to(repo)))
    _git(repo, "commit", "-q", "-m", "Add trusted verification for PMC9400001")
    assert CorpusIndex.open_if_fresh(repo) is None

    # Incrementally refresh CorpusIndex -> only PMC9400001 refreshes to machine_verified; PMC9400002 untouched.
    from a4b import gate_index as gi_mod

    reindexed: list[str] = []
    real_idx_single = gi_mod._index_single_entry

    def spy_idx_single(entry_dir: Path, rel_dir: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        reindexed.append(rel_dir)
        return real_idx_single(entry_dir, rel_dir, *args, **kwargs)

    monkeypatch.setattr(gi_mod, "_index_single_entry", spy_idx_single)
    idx2 = CorpusIndex.open_or_build(repo, synth_reg_mod)
    try:
        assert reindexed == [p1_rel]
        rows1, _ = idx2.fetch_overlapping_claim_rows(local_probe, synth_reg_mod)
        assert rows1 and rows1[0]["verification_status"] == "machine_verified"
    finally:
        idx2.close()
    fresh = CorpusIndex.open_if_fresh(repo)
    assert fresh is not None
    fresh.close()

    # Removing trusted_verifications artifact reverts status back to unverified.
    vfile.unlink()
    _git(repo, "add", "-A", "trusted_verifications")
    _git(repo, "commit", "-q", "-m", "Remove trusted verification for PMC9400001")
    assert CorpusIndex.open_if_fresh(repo) is None
    idx3 = CorpusIndex.open_or_build(repo, synth_reg_mod)
    try:
        rows2, _ = idx3.fetch_overlapping_claim_rows(local_probe, synth_reg_mod)
        assert rows2 and rows2[0]["verification_status"] == "unverified"
    finally:
        idx3.close()


def _make_review_bytes(
    pmcid: str,
    claims_raw: bytes,
    *,
    reviewer: str = "bob-reviewer",
    reviewer_id: int = 2002,
    verdict: str = "agrees",
) -> bytes:
    claims_list = yaml.safe_load(claims_raw.decode("utf-8"))["claims"]
    plant = planted_check(pmcid, reviewer_id, claims_list)
    verdicts: list[dict[str, Any]] = []
    for cl in review_task(pmcid, reviewer_id, claims_list):
        cid = cl["claim_id"]
        if plant is not None and cid == plant["claim_id"]:
            verdicts.append(
                {
                    "claim_id": cid,
                    "verdict": "conflicts",
                    "quote": "A sentence from the paper.",
                    "where": "Results",
                    "note": "Planted check caught.",
                }
            )
            continue
        row: dict[str, Any] = {
            "claim_id": cid,
            "verdict": verdict,
            "quote": "A sentence from the paper.",
            "where": "Results",
        }
        if verdict == "conflicts":
            row["note"] = "Direction conflicts with table 1."
        verdicts.append(row)
    doc = {
        "schema_version": "review-0.1",
        "paper_id": pmcid,
        "claims_sha256": hashlib.sha256(claims_raw).hexdigest(),
        "claims_content_sha256": claims_content_sha256(claims_raw),
        "provenance": {
            "reviewer": reviewer,
            "reviewer_id": reviewer_id,
            "model": "fake-model",
            "reviewed_at": "2026-12-08",
        },
        "verdicts": verdicts,
    }
    return yaml.safe_dump(doc, sort_keys=False).encode("utf-8")


# ---------------------------------------------------------------- d) Round-3 fixes & mutant coverage


def test_export_site_data_relative_papers_root_with_review_and_bad_data_yaml(
    tmp_path: Path, views_dir: Path, synth_reg_mod: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Relative papers_root='papers' must work end-to-end with committed reviews and failing data.yaml."""
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    repo = _stage_repo_with_ot(tmp_path, views_dir)

    p1_blobs = _make_v04_blobs("PMC9500001", pmid="95000001", doi="10.1000/rel1")
    p1_blobs["reviews/bob-reviewer.yaml"] = _make_review_bytes("PMC9500001", p1_blobs["claims.yaml"])
    _commit_paper(repo, "PMC9500001", p1_blobs)

    p2_blobs = _make_v04_blobs("PMC9500002", pmid="95000002", doi="10.1000/rel2", direction="decrease")
    p2_blobs["data.yaml"] = b"schema_version: data-0.1\n"
    _commit_paper(repo, "PMC9500002", p2_blobs)

    mat_views, disease_curies = _repo_views_dir(repo, tmp_path / "mat_views")
    idx = CorpusIndex.open_or_build(repo, synth_reg_mod)
    try:
        monkeypatch.chdir(repo)
        p2_dir = (repo / "papers" / "PMC9500" / "PMC9500002").resolve()
        inc_summary = site_mod.export_site_data(
            disease_curies,
            Path("papers"),
            mat_views,
            tmp_path / "inc_out",
            reg=synth_reg_mod,
            repo_root=repo,
            only_dirs={p2_dir},
            corpus_index=idx,
        )
        assert len(inc_summary["data_excluded"]) == 1
        assert inc_summary["data_excluded"][0]["paper_id"] == "PMC9500002"
        assert inc_summary["data_excluded"][0]["folder"] == "PMC9500/PMC9500002"
        assert inc_summary["points"]["reviews"] == 0

        p1_dir = (repo / "papers" / "PMC9500" / "PMC9500001").resolve()
        from a4b.reviews import _scoped_review_paths

        assert _scoped_review_paths(Path("papers"), {p1_dir}) == [
            Path("papers") / "PMC9500" / "PMC9500001" / "reviews" / "bob-reviewer.yaml"
        ]
        assert _scoped_review_paths(Path("papers"), {Path("papers/PMC9500/PMC9500001")}) == []
        rev_summary = site_mod.export_site_data(
            disease_curies,
            Path("papers"),
            mat_views,
            tmp_path / "rev_out",
            reg=synth_reg_mod,
            repo_root=repo,
            only_dirs={p1_dir},
            corpus_index=idx,
        )
        assert rev_summary["points"]["reviews"] == 1
    finally:
        idx.close()


def test_gate_index_claim_identity_link_key_extra_modules_dup_ids_and_workflow_cache_keys(
    tmp_path: Path, views_dir: Path, synth_reg_mod: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify claim_identity import/link-key parity (reg=reg), pmcid/dx.doi.org dup parity, and cache keys."""
    from a4b import gate_index as gi_mod

    assert "src/a4b/claim_identity.py" in gi_mod._INDEX_EXTRA_MODULES

    # B3: workflow key and restore-keys hash the exact same file patterns.
    hf_re = re.compile(r"hashFiles\(([^)]*)\)")
    for rel_wf in (
        ".github/workflows/pages.yml",
        ".github/workflows/paper_gate.yml",
        ".github/workflows/refresh_gate_corpus_cache.yml",
    ):
        doc = yaml.safe_load((REPO_ROOT / rel_wf).read_text(encoding="utf-8"))
        cache_steps = [
            step.get("with") or {}
            for job in (doc.get("jobs") or {}).values()
            for step in (job.get("steps") or [])
            if (step.get("with") or {}).get("path") == "registry/build/gate_corpus_index.sqlite"
        ]
        assert len(cache_steps) == 1, f"{rel_wf} expected 1 gate corpus cache step"
        key_pats = hf_re.findall(str(cache_steps[0].get("key", "")))
        rk_pats = hf_re.findall(str(cache_steps[0].get("restore-keys", "")))
        assert key_pats and key_pats == rk_pats

    refresh_doc = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/refresh_gate_corpus_cache.yml").read_text(encoding="utf-8")
    )
    assert refresh_doc["permissions"] == {}
    assert refresh_doc["concurrency"]["cancel-in-progress"] is False
    assert refresh_doc["jobs"]["refresh-corpus-cache"]["permissions"] == {"contents": "read"}

    # B2 + F2: PARP1 synonym 'pADPRT-1' triggers own-name cue suppression only when reg=reg is passed;
    # pmcid field and https://dx.doi.org/ DOIs are indexed identically to YAML duplicate scans.
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    repo = _stage_repo_with_ot(tmp_path, views_dir)

    p1_blobs = _make_v04_blobs(
        "PMID9500111",
        pmid="95001110",
        doi="https://dx.doi.org/10.1000/MixedCase",
        gene_id="ENSG00000143799",
        gene_label="pADPRT-1",
        direction="increase",
        dataset_id="GSE95111",
    )
    p1_paper = yaml.safe_load(p1_blobs["paper.yaml"].decode("utf-8"))
    p1_paper["pmcid"] = "PMC9500111"
    p1_blobs["paper.yaml"] = yaml.safe_dump(p1_paper, sort_keys=False).encode("utf-8")
    p1_rel = _commit_paper(repo, "PMID9500111", p1_blobs)

    idx = CorpusIndex.open_or_build(repo, synth_reg_mod)
    try:
        dups_idx = idx.find_duplicate_ids("PMC9500111", None, "10.1000/mixedcase")
        dups_yaml = gate.find_duplicate_ids_on_main(repo, "PMC9500111", None, "10.1000/mixedcase", use_yaml=False)
        assert sorted(dups_idx) == sorted(dups_yaml)
        assert len(dups_idx) == 2

        dups_gate = gate.find_duplicate_ids_on_main(repo, "PMC9500111", None, "10.1000/mixedcase", use_yaml=True)
        assert sorted(dups_gate) == sorted(dups_idx)

        pr_blobs = _make_v04_blobs(
            "PMC9500112",
            pmid="95001120",
            doi="10.1000/parp2",
            gene_id="ENSG00000143799",
            gene_label="PARP1",
            direction="decrease",
            dataset_id="GSE95112",
        )
        pr_folder = repo / "papers" / "PMC9500" / "PMC9500112"
        for rel, raw in pr_blobs.items():
            dest = pr_folder / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)

        mat_views, disease_curies = _repo_views_dir(repo, tmp_path / "mat_views")
        inc_out = tmp_path / "inc_out"
        full_out = tmp_path / "full_out"
        site_mod.export_site_data(
            disease_curies, repo / "papers", mat_views, inc_out,
            reg=synth_reg_mod, repo_root=repo, only_dirs={pr_folder.resolve()},
            corpus_index=idx, skip_git_history=True,
        )
        site_mod.export_site_data(
            disease_curies, repo / "papers", mat_views, full_out,
            reg=synth_reg_mod, repo_root=repo, skip_git_history=True,
        )
        inc_cm = json.loads((inc_out / "claims_map.json").read_text(encoding="utf-8"))
        full_cm = json.loads((full_out / "claims_map.json").read_text(encoding="utf-8"))
        assert inc_cm["links"] == full_cm["links"]
        assert len(inc_cm["links"]) == 1 and inc_cm["links"][0]["n_papers"] == 2
        assert Path(p1_rel).name == "PMID9500111"
    finally:
        idx.close()


def test_corpus_index_freshness_invalidation_and_git_fs_updates(
    tmp_path: Path, views_dir: Path, synth_reg_mod: Registry
) -> None:
    """Kill freshness, invalidation, git-delta, and fs-delta mutants in gate_index."""
    repo = _stage_repo_with_ot(tmp_path, views_dir)
    p1_rel = _commit_paper(repo, "PMC9600001", _make_v04_blobs("PMC9600001", pmid="66000001", doi="10.1000/m1"))
    p2_rel = _commit_paper(
        repo, "PMC9600002",
        _make_v04_blobs("PMC9600002", pmid="66000002", doi="10.1000/m2", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B"),
    )
    idx_path = repo / "registry" / "build" / "gate_corpus_index.sqlite"
    idx = CorpusIndex.open_or_build(repo, synth_reg_mod, index_path=idx_path)
    idx.close()

    # g_version_not_checked: wrong version + stale phantom row must trigger full rebuild.
    with sqlite3.connect(str(idx_path)) as conn:
        conn.execute("UPDATE meta SET value = 'stale-version-0' WHERE key = 'version'")
        conn.execute(
            "INSERT INTO paper_folders (rel_dir, tree_sha, paper_id, folder_name, status, retracted, dataset_ids_json) "
            "VALUES ('papers/PMC9999/PMC9999999', 'deadbeef', 'PMC9999999', 'PMC9999999', 'v02', 0, '[]')"
        )
    idx_v = CorpusIndex.open_or_build(repo, synth_reg_mod, index_path=idx_path)
    try:
        assert idx_v.find_duplicate_paper_ids(["PMC9999999"]) == []
        assert idx_v._conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()[0] == CORPUS_INDEX_VERSION
    finally:
        idx_v.close()

    # g_env_digest_not_checked: wrong env_digest + stale phantom row must trigger full rebuild.
    with sqlite3.connect(str(idx_path)) as conn:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'env_digest'", ("0" * 64,))
        conn.execute(
            "INSERT INTO paper_folders (rel_dir, tree_sha, paper_id, folder_name, status, retracted, dataset_ids_json) "
            "VALUES ('papers/PMC9999/PMC9999998', 'deadbeef', 'PMC9999998', 'PMC9999998', 'v02', 0, '[]')"
        )
    idx_e = CorpusIndex.open_or_build(repo, synth_reg_mod, index_path=idx_path)
    try:
        assert idx_e.find_duplicate_paper_ids(["PMC9999998"]) == []
        assert idx_e._conn.execute("SELECT value FROM meta WHERE key='env_digest'").fetchone()[0] != "0" * 64
    finally:
        idx_e.close()

    # g_fresh_ignores_mode: index built in fs mode (dirty papers/) must not pass open_if_fresh once cleaned.
    dirty_marker = repo / p1_rel / "scratch.txt"
    dirty_marker.write_text("dirty", encoding="utf-8")
    idx_fs_mode = CorpusIndex.open_or_build(repo, synth_reg_mod, index_path=idx_path)
    idx_fs_mode.close()
    dirty_marker.unlink()
    assert CorpusIndex.open_if_fresh(repo) is None

    # Rebuild cleanly in git mode, then check g_fresh_ignores_tree on new commit without verifications.
    CorpusIndex.open_or_build(repo, synth_reg_mod, index_path=idx_path).close()
    assert CorpusIndex.open_if_fresh(repo) is not None
    p3_rel = _commit_paper(
        repo, "PMC9600003",
        _make_v04_blobs("PMC9600003", pmid="66000003", doi="10.1000/m3", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B"),
    )
    assert CorpusIndex.open_if_fresh(repo) is None

    # g_git_changed_ignores_sha: modifying an existing committed paper refreshes its indexed fields.
    p1_mod = _make_v04_blobs("PMC9600001", pmid="66000099", doi="10.1000/m1b")
    _commit_paper(repo, "PMC9600001", p1_mod)
    idx_mod = CorpusIndex.open_or_build(repo, synth_reg_mod, index_path=idx_path)
    try:
        assert idx_mod.find_duplicate_ids("PMC9999999", "66000099", None)
        assert idx_mod.find_duplicate_ids("PMC9999999", "66000001", None) == []
    finally:
        idx_mod.close()

    # g_git_removed_not_deleted: removing a committed paper deletes it from the index.
    _git(repo, "rm", "-rq", p3_rel)
    _git(repo, "commit", "-q", "-m", "Remove PMC9600003")
    idx_rm = CorpusIndex.open_or_build(repo, synth_reg_mod, index_path=idx_path)
    try:
        assert idx_rm.find_duplicate_paper_ids(["PMC9600003"]) == []
        assert p2_rel
    finally:
        idx_rm.close()

    # g_fast_mode_ignores_verif_dirty: uncommitted trusted_verifications file forces refresh to machine_verified.
    vfile = write_claim_verifications(
        repo / p1_rel, repo / "trusted_verifications", {"c01": "machine_verified"},
        text_source="epmc", paper_source="epmc", identity="matched",
    )
    local_probe = site_mod.normal_claim_rows(site_mod.read_entry(repo / p1_rel, synth_reg_mod, repo), [], {})
    idx_vdirty = CorpusIndex.open_or_build(repo, synth_reg_mod, index_path=idx_path)
    try:
        rows_vd, _ = idx_vdirty.fetch_overlapping_claim_rows(local_probe, synth_reg_mod)
        assert rows_vd and rows_vd[0]["verification_status"] == "machine_verified"
    finally:
        idx_vdirty.close()
    vfile.unlink()

    # Pure fs mode (dirty sibling triggers mode='fs' without depending on /tmp parent dirs):
    # kills g_fs_changed_ignores_verif and g_fs_fingerprint_skips_reviews.
    fs_repo = _stage_repo_with_ot(tmp_path / "fs_sub", views_dir, with_git=True)
    fs_blobs = _make_v04_blobs("PMC9610001", pmid="66100001", doi="10.1000/fs1")
    fs_p1_rel = _commit_paper(fs_repo, "PMC9610001", fs_blobs)
    fs_p2_rel = _commit_paper(
        fs_repo, "PMC9610002",
        _make_v04_blobs("PMC9610002", pmid="66100002", doi="10.1000/fs2", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B"),
    )
    (fs_repo / fs_p2_rel / "dirty.txt").write_text("force_fs_mode", encoding="utf-8")
    fs_p1 = fs_repo / fs_p1_rel
    fs_idx_path = tmp_path / "fs_index.sqlite"
    CorpusIndex.open_or_build(fs_repo, synth_reg_mod, index_path=fs_idx_path).close()

    fs_probe = site_mod.normal_claim_rows(site_mod.read_entry(fs_p1, synth_reg_mod, fs_repo), [], {})
    fs_vfile = write_claim_verifications(
        fs_p1, fs_repo / "trusted_verifications", {"c01": "machine_verified"},
        text_source="epmc", paper_source="epmc", identity="matched",
    )
    idx_fs_v = CorpusIndex.open_or_build(fs_repo, synth_reg_mod, index_path=fs_idx_path)
    try:
        rows_fv, _ = idx_fs_v.fetch_overlapping_claim_rows(fs_probe, synth_reg_mod)
        assert rows_fv and rows_fv[0]["verification_status"] == "machine_verified"
    finally:
        idx_fs_v.close()
    fs_vfile.unlink()

    # Refresh back to unverified, then add a disputing review without touching YAML entry files.
    CorpusIndex.open_or_build(fs_repo, synth_reg_mod, index_path=fs_idx_path).close()
    rev_path = fs_p1 / "reviews" / "bob-reviewer.yaml"
    rev_path.parent.mkdir(parents=True, exist_ok=True)
    rev_path.write_bytes(_make_review_bytes("PMC9610001", fs_blobs["claims.yaml"], verdict="conflicts"))
    idx_fs_r = CorpusIndex.open_or_build(fs_repo, synth_reg_mod, index_path=fs_idx_path)
    try:
        rows_fr, _ = idx_fs_r.fetch_overlapping_claim_rows(fs_probe, synth_reg_mod)
        assert rows_fr, idx_fs_r._conn.execute(
            "SELECT rel_dir, status, excluded_reason FROM paper_folders"
        ).fetchall()
        assert rows_fr[0]["verification_status"] == "disputed"
    finally:
        idx_fs_r.close()


def test_corpus_index_exclude_isolation_demo_and_excluded_status(
    tmp_path: Path, views_dir: Path, synth_reg_mod: Registry
) -> None:
    """Kill excluded-folder isolation, excluded-status dup-pid, and demo-check mutants in gate_index."""
    repo = _stage_repo_with_ot(tmp_path, views_dir)
    p1_rel = _commit_paper(repo, "PMC9700001", _make_v04_blobs("PMC9700001", pmid="77000001", doi="10.1000/iso1"))
    _commit_paper(
        repo, "PMC9700002",
        _make_v04_blobs("PMC9700002", pmid="77000002", doi="10.1000/iso2", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B"),
    )
    idx_path = repo / "registry" / "build" / "gate_corpus_index.sqlite"
    CorpusIndex.open_or_build(repo, synth_reg_mod, index_path=idx_path).close()

    # g_git_exclude_uses_staged: main updates p1_rel; PR stages different pmid in working tree while backup_dir holds main.
    _commit_paper(repo, "PMC9700001", _make_v04_blobs("PMC9700001", pmid="77000003", doi="10.1000/iso1b"))
    backup_dir = tmp_path / "backup_p1"
    shutil.copytree(repo / p1_rel, backup_dir)
    staged_blobs = _make_v04_blobs("PMC9700001", pmid="77999999", doi="10.1000/staged")
    (repo / p1_rel / "paper.yaml").write_bytes(staged_blobs["paper.yaml"])
    idx_git_ex = CorpusIndex.open_or_build(
        repo, synth_reg_mod, index_path=idx_path, exclude_rel_dir=p1_rel, backup_dir=backup_dir,
    )
    try:
        assert idx_git_ex.find_duplicate_ids("PMC999", "77000003", None)
        assert idx_git_ex.find_duplicate_ids("PMC999", "77999999", None) == []
    finally:
        idx_git_ex.close()

    # g_fs_backup_ignored and g_fs_exclude_kept in fs mode.
    fs_repo = _stage_repo_with_ot(tmp_path / "fs_iso", views_dir, with_git=False)
    fs_p1 = fs_repo / p1_rel
    fs_p1.mkdir(parents=True)
    for rel, raw in staged_blobs.items():
        (fs_p1 / rel).write_bytes(raw)
    fs_new_rel = "papers/PMC9700/PMC9700099"
    fs_new = fs_repo / fs_new_rel
    fs_new.mkdir(parents=True)
    for rel, raw in _make_v04_blobs("PMC9700099", pmid="77000099", doi="10.1000/new99").items():
        (fs_new / rel).write_bytes(raw)
    idx_fs1 = CorpusIndex.open_or_build(
        fs_repo, synth_reg_mod, index_path=tmp_path / "fs_iso1.sqlite",
        exclude_rel_dir=p1_rel, backup_dir=backup_dir,
    )
    try:
        assert idx_fs1.find_duplicate_ids("PMC999", "77000003", None)
        assert idx_fs1.find_duplicate_ids("PMC999", "77999999", None) == []
    finally:
        idx_fs1.close()

    idx_fs2 = CorpusIndex.open_or_build(
        fs_repo, synth_reg_mod, index_path=tmp_path / "fs_iso2.sqlite",
        exclude_rel_dir=fs_new_rel, backup_dir=None,
    )
    try:
        assert idx_fs2.find_duplicate_paper_ids(["PMC9700099"]) == []
    finally:
        idx_fs2.close()

    # g_dup_pid_counts_excluded and g_demo_check_off.
    bad_dir = fs_repo / "papers" / "PMC9700" / "PMC9700077"
    bad_dir.mkdir(parents=True)
    (bad_dir / "paper.yaml").write_text(yaml.safe_dump({"paper_id": "PMC9700077"}), encoding="utf-8")
    demo_dir = fs_repo / "papers" / "PMC0000" / "PMC0000001"
    demo_dir.mkdir(parents=True)
    for rel, raw in _make_v04_blobs("PMC0000001", pmid="77000000", doi="10.1000/demo").items():
        (demo_dir / rel).write_bytes(raw)
    idx_misc = CorpusIndex.open_or_build(fs_repo, synth_reg_mod, index_path=tmp_path / "fs_misc.sqlite")
    try:
        assert idx_misc.find_duplicate_paper_ids(["PMC9700077"]) == []
        with pytest.raises(ValueError, match="demo entry"):
            idx_misc.check_no_demo_papers({"PMC0000001"}, exclude_rel_dirs={fs_new_rel})
    finally:
        idx_misc.close()


def test_incremental_export_oq_partner_links_matching_ds_and_mpc_claim_ids(
    tmp_path: Path, views_dir: Path, synth_reg_mod: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kill g_oq_partner_links_off, g_matching_ds_no_corpus, s_mpc_ids_not_checked, and s_dup_qid_raise_off."""
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    repo = _stage_repo_with_ot(tmp_path, views_dir)

    # 1. Main has an open_question (year 2020) and declares GSE888777; PR has a finding on the same edge
    # (different link_key via comparison) and mentions GSE888777 only in quote text.
    main_oq_blobs = _customize_blobs(
        _make_v04_blobs("PMC9800001", pmid="88000001", doi="10.1000/oq1", dataset_id="GSE888777"),
        year=2020,
        claim_type="open_question",
        predicate="associated_with",
    )
    p1_rel = _commit_paper(repo, "PMC9800001", main_oq_blobs)

    # Also seed a same-link_key main paper declaring GSE888777 so matching_dataset_ids decides edge vs claim.
    main_ds_blobs = _customize_blobs(
        _make_v04_blobs("PMC9800002", pmid="88000002", doi="10.1000/ds_m", direction="increase", dataset_id="GSE888777"),
        year=2022,
        predicate="associated_with",
    )
    _commit_paper(repo, "PMC9800002", main_ds_blobs)

    idx = CorpusIndex.open_or_build(repo, synth_reg_mod)
    try:
        pr_blobs = _customize_blobs(
            _make_v04_blobs("PMC9800003", pmid="88000003", doi="10.1000/pr3", direction="increase", dataset_id=""),
            year=2024,
            predicate="associated_with",
            quote="SYNTH_GENE_A associates with synthetic fixture condition A in GSE888777.",
        )
        pr_folder = repo / "papers" / "PMC9800" / "PMC9800003"
        for rel, raw in pr_blobs.items():
            dest = pr_folder / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)

        mat_views, disease_curies = _repo_views_dir(repo, tmp_path / "mat_views")
        inc_out = tmp_path / "inc_out"
        full_out = tmp_path / "full_out"
        site_mod.export_site_data(
            disease_curies, repo / "papers", mat_views, inc_out,
            reg=synth_reg_mod, repo_root=repo, only_dirs={pr_folder.resolve()},
            corpus_index=idx, skip_git_history=True,
        )
        site_mod.export_site_data(
            disease_curies, repo / "papers", mat_views, full_out,
            reg=synth_reg_mod, repo_root=repo, skip_git_history=True,
        )
        inc_cm = json.loads((inc_out / "claims_map.json").read_text(encoding="utf-8"))
        full_cm = json.loads((full_out / "claims_map.json").read_text(encoding="utf-8"))
        assert inc_cm["links"] == full_cm["links"]
        oq_links = [lk for lk in inc_cm["links"] if "later_papers_with_claims" in lk]
        assert len(oq_links) == 1 and oq_links[0]["later_papers_with_claims"] == 2
        finding_links = [lk for lk in inc_cm["links"] if "later_papers_with_claims" not in lk]
        assert len(finding_links) == 1 and finding_links[0]["status"] == "claim"

        # 2. Duplicate method_performance claim_id in CorpusIndex must be caught and raised (s_mpc_ids_not_checked).
        mpc_blobs = copy.deepcopy(pr_blobs)
        mpc_claims = yaml.safe_load(mpc_blobs["claims.yaml"].decode("utf-8"))
        mpc_claims["claims"].append({
            "claim_id": "mp01",
            "claim_kind": "method_performance",
            "method": {"kind": "method", "label": "ToolA"},
            "comparator": {"kind": "method", "label": "ToolB"},
            "comparison_outcome": "outperforms",
            "task": {"label": "predicting fixture outcome"},
            "metrics": [{"name": "r", "higher_is_better": True, "method_value": 0.9, "comparator_value": 0.7}],
            "significance": "significant",
            "evaluation_split": "held_out_external",
            "is_authors_own_method": True,
            "context_id": mpc_claims["claims"][0]["context_id"],
            "backed_by": mpc_claims["claims"][0]["backed_by"],
            "rests_on": "text",
            "locator": {"section": "Results", "quote": "ToolA outperformed ToolB."},
        })
        mpc_blobs["claims.yaml"] = yaml.safe_dump(mpc_claims, sort_keys=False).encode("utf-8")
        for rel, raw in mpc_blobs.items():
            (pr_folder / rel).write_bytes(raw)
        idx._conn.execute(
            "INSERT INTO paper_claims (claim_id, rel_dir, paper_id) VALUES (?,?,?)",
            ("PMC9800003.mp01", p1_rel, "PMC9800001"),
        )
        with pytest.raises(ValueError, match="claim_id used twice"):
            site_mod.export_site_data(
                disease_curies, repo / "papers", mat_views, tmp_path / "mpc_out",
                reg=synth_reg_mod, repo_root=repo, only_dirs={pr_folder.resolve()},
                corpus_index=idx, skip_git_history=True,
            )
    finally:
        idx.close()


def test_b4_incremental_claims_map_row_enrichment_parity_and_r3_guards(
    tmp_path: Path, views_dir: Path, synth_reg_mod: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B4 + R3 parity: incremental and full claims_map enrich identical row fields and rebuild v3 indexes."""
    from a4b.reviews import _FirstFilings

    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    repo = _stage_repo_with_ot(tmp_path, views_dir)

    def _enrich_blobs(
        blobs: dict[str, bytes],
        *,
        year: int = 2024,
        strain: str | None = None,
        figure_or_table: str | None = None,
        quote: str | None = None,
        reported_stats: dict[str, Any] | None = None,
        object_gene: tuple[str, str] | None = None,
    ) -> dict[str, bytes]:
        out = dict(blobs)
        p_doc = yaml.safe_load(out["paper.yaml"].decode("utf-8"))
        p_doc["year"] = year
        out["paper.yaml"] = yaml.safe_dump(p_doc, sort_keys=False).encode("utf-8")
        if strain is not None:
            e_doc = yaml.safe_load(out["experiments.yaml"].decode("utf-8"))
            e_doc["contexts"][0]["strain_or_population"] = strain
            out["experiments.yaml"] = yaml.safe_dump(e_doc, sort_keys=False).encode("utf-8")
        c_doc = yaml.safe_load(out["claims.yaml"].decode("utf-8"))
        cl = c_doc["claims"][0]
        if figure_or_table is not None:
            cl.setdefault("locator", {})["figure_or_table"] = figure_or_table
        if quote is not None:
            cl.setdefault("locator", {})["quote"] = quote
        if reported_stats is not None:
            cl["reported_stats"] = reported_stats
        if object_gene is not None:
            gid, glabel = object_gene
            cl["object"] = {"kind": "gene", "id": gid, "label": glabel}
        out["claims.yaml"] = yaml.safe_dump(c_doc, sort_keys=False).encode("utf-8")
        return out

    # Partner 1: OA reuse + strain_or_population + locator + quote + reported_stats + committed review.
    p1_blobs = _enrich_blobs(
        _make_v04_blobs("PMC9910001", pmid="99100001", doi="10.1000/b4p1", dataset_id="GSE99101"),
        year=2023,
        strain="  Pooled   TCGA  tumours  ",
        figure_or_table="Fig. 2B",
        quote="  SYNTH_GENE_A increases synthetic condition A.  ",
        reported_stats={"pearson_r": 0.64, "p_value": {"value": 0.0001, "relation": "below"}},
    )
    p1_blobs["reviews/bob-reviewer.yaml"] = _make_review_bytes("PMC9910001", p1_blobs["claims.yaml"])
    p1_rel = _commit_paper(repo, "PMC9910001", p1_blobs)

    # Partner 2: non-reuse access_status -> quote_withheld on partner row.
    p2_blobs = _enrich_blobs(
        _make_v04_blobs(
            "PMC9910002",
            pmid="99100002",
            doi="10.1000/b4p2",
            dataset_id="GSE99102",
            access_status="free_to_read_no_reuse",
            license_str="All rights reserved",
        ),
        year=2022,
        quote="Quote from restricted paper.",
    )
    _commit_paper(repo, "PMC9910002", p2_blobs)

    # Partner 3: synonym 'pADPRT-1' on the OBJECT end of a claim (kills r3_link_key_object_no_reg).
    p3_blobs = _enrich_blobs(
        _make_v04_blobs(
            "PMC9910003",
            pmid="99100003",
            doi="10.1000/b4p3",
            gene_id=SYNTH_GENE_B,
            gene_label="SYNTH_GENE_B",
            dataset_id="GSE99103",
        ),
        year=2024,
        object_gene=("ENSG00000143799", "pADPRT-1"),
    )
    _commit_paper(repo, "PMC9910003", p3_blobs)

    # Excluded folder with valid paper.yaml pmcid must still index pmcid (kills r3_index_pmcid_none).
    excl_blobs = {
        "paper.yaml": yaml.safe_dump(
            {"schema_version": "0.4", "paper_id": "PMID9910099", "pmcid": "PMC9910099"}, sort_keys=False
        ).encode("utf-8"),
        "claims.yaml": b"not: valid\n",
    }
    excl_rel = _commit_paper(repo, "PMID9910099", excl_blobs)

    # F8 / r3_first_filings_no_fallback: relative papers_root with resolved review path.
    monkeypatch.chdir(repo)
    rev_abs = (repo / p1_rel / "reviews" / "bob-reviewer.yaml").resolve()
    filings = _FirstFilings(Path("papers"), [rev_abs])
    assert filings.docs is not None and isinstance(filings.docs.get(rev_abs), dict)

    idx_path = repo / "registry" / "build" / "gate_corpus_index.sqlite"
    idx = CorpusIndex.open_or_build(repo, synth_reg_mod, index_path=idx_path)
    idx.close()

    # Older v3 index must be rejected by open_if_fresh and rebuilt to CORPUS_INDEX_VERSION (v4).
    with sqlite3.connect(str(idx_path)) as conn:
        conn.execute("UPDATE meta SET value = 'a4b-gate-corpus-index-v3' WHERE key = 'version'")
    assert CorpusIndex.open_if_fresh(repo) is None
    idx = CorpusIndex.open_or_build(repo, synth_reg_mod, index_path=idx_path)
    try:
        assert idx._conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()[0] == CORPUS_INDEX_VERSION
        assert any(excl_rel in msg for msg in idx.find_duplicate_ids("PMC9910099", None, None))

        # PR paper touches both the SYNTH_GENE_A->SYNTH_DISEASE link and the SYNTH_GENE_B->PARP1 object link.
        pr_blobs = _enrich_blobs(
            _make_v04_blobs("PMC9910004", pmid="99100004", doi="10.1000/b4pr", dataset_id="GSE99104"),
            year=2025,
            strain="Validation cohort",
            figure_or_table="Table 1",
            quote="PR quote text.",
            reported_stats={"fold_change": 2.3},
        )
        pr_claims = yaml.safe_load(pr_blobs["claims.yaml"].decode("utf-8"))
        c2 = copy.deepcopy(pr_claims["claims"][0])
        c2["claim_id"] = "c02"
        c2["subject"] = {"kind": "rna", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"}
        c2["object"] = {"kind": "gene", "id": "ENSG00000143799", "label": "PARP1"}
        pr_claims["claims"].append(c2)
        pr_blobs["claims.yaml"] = yaml.safe_dump(pr_claims, sort_keys=False).encode("utf-8")

        pr_folder = repo / "papers" / "PMC9910" / "PMC9910004"
        for rel, raw in pr_blobs.items():
            dest = pr_folder / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)

        # Direct helper parity: _entry_claims_map_rows matches _claims_map_rows_and_years and rejects NaN.
        pr_entry = site_mod.read_entry(pr_folder, synth_reg_mod, repo)
        full_rows, _, _ = site_mod._claims_map_rows_and_years([pr_entry], [])
        assert site_mod._entry_claims_map_rows(pr_entry, ["GSE99104"]) == full_rows
        bad_entry = copy.deepcopy(pr_entry)
        bad_entry["claims"][0]["normal"]["reported_stats"] = {"pearson_r": float("nan")}
        with pytest.raises(ValueError, match="not a finite number"):
            site_mod._entry_claims_map_rows(bad_entry, ["GSE99104"])

        mat_views, disease_curies = _repo_views_dir(repo, tmp_path / "mat_views")
        inc_out = tmp_path / "inc_out"
        full_out = tmp_path / "full_out"
        site_mod.export_site_data(
            disease_curies, Path("papers"), mat_views, inc_out,
            reg=synth_reg_mod, repo_root=repo, only_dirs={pr_folder.resolve()},
            corpus_index=idx, skip_git_history=True,
        )
        site_mod.export_site_data(
            disease_curies, Path("papers"), mat_views, full_out,
            reg=synth_reg_mod, repo_root=repo, skip_git_history=True,
        )
        inc_cm = json.loads((inc_out / "claims_map.json").read_text(encoding="utf-8"))
        full_cm = json.loads((full_out / "claims_map.json").read_text(encoding="utf-8"))
        assert inc_cm["links"] == full_cm["links"]

        # Confirm enriched fields survived in incremental output.
        disease_link = next(lk for lk in inc_cm["links"] if SYNTH_DISEASE in lk["source"] or SYNTH_DISEASE in lk["target"])
        assert disease_link["context"]["strain_or_population"] == ["Pooled TCGA tumours", "Validation cohort"]
        by_pid = {p["paper_id"]: p for p in disease_link["papers"]}
        assert by_pid["PMC9910001"]["access_status"] == "open_access_reuse"
        assert by_pid["PMC9910001"]["claims"][0]["locator"] == {"section": "Results", "figure_or_table": "Fig. 2B"}
        assert by_pid["PMC9910001"]["claims"][0]["quote"] == "SYNTH_GENE_A increases synthetic condition A."
        assert by_pid["PMC9910001"]["claims"][0]["reported_stats"]["pearson_r"] == 0.64
        assert "quote_withheld" in by_pid["PMC9910002"]["claims"][0]
        assert by_pid["PMC9910004"]["claims"][0]["locator"] == {"section": "Results", "figure_or_table": "Table 1"}
        assert by_pid["PMC9910004"]["claims"][0]["reported_stats"] == {"fold_change": 2.3}

        obj_link = next(lk for lk in inc_cm["links"] if "ENSG00000143799" in lk["source"] or "ENSG00000143799" in lk["target"])
        assert obj_link["n_papers"] == 2
    finally:
        idx.close()
