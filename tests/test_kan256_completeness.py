"""KAN-256: completeness check on paper entries and advisory flagging in check_entry and ci_paper_gate."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import socket
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import ci_paper_gate as gate  # noqa: E402
from a4b import paper_text  # noqa: E402
from a4b.completeness import (  # noqa: E402
    check_completeness,
    count_paper_words_and_result_stats,
    extract_paper_figures_and_tables,
    parse_claim_fig_table_refs,
)
from a4b.paper_check_v02 import check_entry, main as check_entry_main  # noqa: E402

VALID_TEMPLATE = REPO_ROOT / "tests" / "fixtures" / "kan152" / "valid_entry"
PMCID = "PMC0000256"
GROUNDED_QUOTE = "FAKE_GENE_1 RNA was higher in fixture disease A donors than in fixture healthy donors."


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("tests must not touch the network")

    monkeypatch.setattr(paper_text, "_http_get", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)


def _build_entry(
    tmp_path: Path,
    *,
    name: str = "entry",
    claim_specs: list[dict[str, Any]],
    pmcid: str = PMCID,
) -> Path:
    folder = tmp_path / "papers" / pmcid[:7] / pmcid if name == "entry" else tmp_path / name
    shutil.copytree(VALID_TEMPLATE, folder)
    docs = {
        stem: yaml.safe_load((folder / f"{stem}.yaml").read_text(encoding="utf-8"))
        for stem in ("paper", "experiments", "claims")
    }
    for doc in docs.values():
        doc["schema_version"] = "0.4"
    docs["paper"].update(
        paper_id=pmcid,
        pmcid=pmcid,
        kind="research",
        access_status="open_access_reuse",
        license="CC-BY-4.0",
        provenance={"contributor": "alice-bio", "agent": "test-agent", "model": "test-model"},
    )
    docs["experiments"]["paper_id"] = pmcid
    docs["experiments"]["models"] = []
    docs["claims"]["paper_id"] = pmcid
    base_claim = docs["claims"]["claims"][0]
    built_claims: list[dict[str, Any]] = []
    for idx, spec in enumerate(claim_specs, start=1):
        claim = yaml.safe_load(yaml.safe_dump(base_claim))
        claim["claim_id"] = f"{pmcid}.c{idx:02d}"
        claim["rests_on"] = spec.get("rests_on", "both")
        locator: dict[str, Any] = {
            "section": spec.get("section", "Results"),
            "quote": spec.get("quote", GROUNDED_QUOTE),
        }
        if spec.get("figure_or_table"):
            locator["figure_or_table"] = spec["figure_or_table"]
        elif claim["rests_on"] == "text":
            locator.pop("figure_or_table", None)
        claim["locator"] = locator
        built_claims.append(claim)
    docs["claims"]["claims"] = built_claims
    for stem, doc in docs.items():
        (folder / f"{stem}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return folder


def _make_text_with_words(
    *,
    n_figures: int,
    n_tables: int = 0,
    total_words: int = 1200,
    stat_sentences: int = 4,
    extra_supp_lines: list[str] | None = None,
    sentinel_phrase: str = "",
) -> str:
    lines = ["# Synthetic Fixture Paper", "", "## Abstract", GROUNDED_QUOTE, ""]
    lines.extend(["## Results", GROUNDED_QUOTE])
    if sentinel_phrase:
        lines.append(sentinel_phrase)
    for f_idx in range(1, n_figures + 1):
        lines.append(f"[Figure {f_idx}]")
        lines.append(f"Measurement in Figure {f_idx}A showed a 2.5-fold increase (n = 12, p = 0.004).")
    for t_idx in range(1, n_tables + 1):
        lines.append(f"[Table {t_idx}]")
        lines.append(f"Summary metrics are listed in Table {t_idx}.")
    for s_idx in range(stat_sentences):
        lines.append(
            f"Cohort assay {s_idx + 1} showed 42% higher readout (t(18) = 3.4, p = 0.003, n = 20)."
        )
    if extra_supp_lines:
        lines.extend(extra_supp_lines)

    # Pad Results body up to requested word count using neutral prose without numbers/figure words.
    current_words = len(" ".join(lines).split())
    pad_needed = max(0, total_words - current_words)
    if pad_needed > 0:
        chunk = " ".join(["synthetic biological observation across fixture samples"] * ((pad_needed // 6) + 1))
        pad_words = chunk.split()[:pad_needed]
        lines.append(" ".join(pad_words) + ".")

    lines.extend([
        "",
        "## Materials and Methods",
        "Samples were processed by standard protocol (n = 500, p < 0.05 threshold applied throughout).",
        "",
        "## References",
        "1. Author A. Synthetic citation about Figure 9 and Table 8 in prior work (2020).",
    ])
    return "\n".join(lines) + "\n"


def test_brief_single_figure_micropublication_is_not_flagged(tmp_path: Path) -> None:
    paper_txt = _make_text_with_words(n_figures=1, n_tables=0, total_words=1500, stat_sentences=4)
    txt_path = tmp_path / "paper.txt"
    txt_path.write_text(paper_txt, encoding="utf-8")

    entry_dir = _build_entry(
        tmp_path,
        claim_specs=[{"figure_or_table": f"Figure 1{panel}"} for panel in ("A", "B", "C", "D")],
    )
    out = check_entry(entry_dir, text_file=txt_path, fetch=False)
    comp = out["completeness"]
    assert out["result"] == "passed"
    assert out["marks"] == []
    assert comp["status"] == "checked"
    assert comp["n_figures"] == 1
    assert comp["n_claims"] == 4
    assert comp["word_count"] < 2500
    assert comp["uncovered_figures"] == []
    assert comp["sparse_flag"] is False
    assert comp["severe_sparse_flag"] is False
    assert comp["reasons"] == []


def test_large_multi_figure_table_paper_with_two_claims_is_flagged_without_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sentinel = "UNIQUE_VERBATIM_SENTINEL_PHRASE_DO_NOT_ECHO_991"
    paper_txt = _make_text_with_words(
        n_figures=5,
        n_tables=2,
        total_words=8000,
        stat_sentences=25,
        sentinel_phrase=f"{sentinel} was observed across assays.",
    )
    txt_path = tmp_path / "paper.txt"
    txt_path.write_text(paper_txt, encoding="utf-8")

    entry_dir = _build_entry(
        tmp_path,
        claim_specs=[
            {"figure_or_table": "Figure 1A"},
            {"figure_or_table": "Table 1"},
        ],
    )
    rc = check_entry_main([str(entry_dir), "--text", str(txt_path), "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    comp = out["completeness"]

    assert out["result"] == "passed"
    assert comp["status"] == "checked"
    assert comp["n_figures"] == 5
    assert comp["n_tables"] == 2
    assert comp["n_claims"] == 2
    assert comp["word_count"] >= 7500
    assert comp["result_stat_sentences"] >= 25
    assert comp["uncovered_figures"] == [2, 3, 4, 5]
    assert comp["uncovered_tables"] == [2]
    assert comp["sparse_flag"] is True
    assert comp["severe_sparse_flag"] is True
    assert any("2, 3, 4, 5" in r for r in comp["reasons"])
    assert any("2" in r and "table" in r.lower() for r in comp["reasons"])
    assert [m["mark"] for m in out["marks"]] == ["sparse_entry"]

    # Zero verbatim paper text echoed in advisory/mark strings.
    combined_messages = " ".join(comp["reasons"] + [m["sentence"] for m in out["marks"]])
    assert sentinel not in combined_messages
    assert GROUNDED_QUOTE not in combined_messages


def test_eight_figure_paper_with_four_uncovered_figures_reports_exact_uncovered_numbers(tmp_path: Path) -> None:
    paper_txt = _make_text_with_words(n_figures=8, n_tables=0, total_words=3500, stat_sentences=8)
    txt_path = tmp_path / "paper.txt"
    txt_path.write_text(paper_txt, encoding="utf-8")

    # 9 claims across Figures 2, 5, 6, 8 -> Figures 1, 3, 4, 7 have 0 claims.
    covered_specs = (
        [{"figure_or_table": "Figure 2A"}, {"figure_or_table": "Figure 2B"}]
        + [{"figure_or_table": "Figure 5A"}, {"figure_or_table": "Figure 5B"}]
        + [{"figure_or_table": "Figure 6A"}, {"figure_or_table": "Figure 6B"}]
        + [{"figure_or_table": "Figure 8A"}, {"figure_or_table": "Figure 8B"}, {"figure_or_table": "Figure 8C"}]
    )
    entry_dir = _build_entry(tmp_path, claim_specs=covered_specs)
    out = check_entry(entry_dir, text_file=txt_path, fetch=False)
    comp = out["completeness"]

    assert out["result"] == "passed"
    assert comp["n_claims"] == 9
    assert comp["n_figures"] == 8
    assert comp["claims_per_figure"] == 1.12
    assert comp["uncovered_figures"] == [1, 3, 4, 7]
    assert comp["sparse_flag"] is True
    assert comp["severe_sparse_flag"] is False
    assert any("1, 3, 4, 7" in r for r in comp["reasons"])


def test_well_covered_four_figure_paper_with_ten_claims_is_not_flagged(tmp_path: Path) -> None:
    paper_txt = _make_text_with_words(n_figures=4, n_tables=1, total_words=4500, stat_sentences=12)
    txt_path = tmp_path / "paper.txt"
    txt_path.write_text(paper_txt, encoding="utf-8")

    specs = (
        [{"figure_or_table": "Figure 1A"}, {"figure_or_table": "Figure 1B"}, {"figure_or_table": "Figure 1C"}]
        + [{"figure_or_table": "Figure 2A"}, {"figure_or_table": "Figure 2B"}]
        + [{"figure_or_table": "Figure 3A"}, {"figure_or_table": "Figure 3B"}, {"figure_or_table": "Figure 3C"}]
        + [{"figure_or_table": "Figure 4A"}, {"figure_or_table": "Figure 4B and Table 1"}]
    )
    entry_dir = _build_entry(tmp_path, claim_specs=specs)
    out = check_entry(entry_dir, text_file=txt_path, fetch=False)
    comp = out["completeness"]

    assert out["result"] == "passed"
    assert out["marks"] == []
    assert comp["n_claims"] == 10
    assert comp["n_figures"] == 4
    assert comp["claims_per_figure"] == 2.5
    assert comp["uncovered_figures"] == []
    assert comp["uncovered_tables"] == []
    assert comp["sparse_flag"] is False
    assert comp["severe_sparse_flag"] is False


def test_no_text_run_returns_not_checked_without_false_flags(tmp_path: Path) -> None:
    entry_dir = _build_entry(
        tmp_path,
        claim_specs=[{"figure_or_table": "Figure 1A"}],
    )
    out = check_entry(entry_dir, fetch=False)
    assert out["result"] == "not checked"
    assert out["completeness"] == {"status": "not_checked"}
    assert out["marks"] == []
    assert check_completeness({"claims": {"claims": []}}, None) == {"status": "not_checked"}
    assert check_completeness({"claims": {"claims": []}}, "   \n") == {"status": "not_checked"}


def test_supplementary_figures_do_not_inflate_main_figure_count(tmp_path: Path) -> None:
    supp_lines = [
        "[Figure S1]",
        "Fig. S1 and Fig. S2 confirmed baseline stability.",
        "Supplementary Fig. 2 and Supplementary Figure 3 showed additional controls.",
        "Extended Data Fig. 1 and Extended Data Table 1 present cohort metadata.",
        "SI Appendix, Fig. S3 and SI Appendix, Table 2 report auxiliary counts.",
        "Additional file 1: Fig. 4 and Appendix Fig. 5 provide extra plots.",
        "Figure 1—figure supplement 1B–E and Figure 1—figure supplement 2 showed replicates.",
        "S1 Fig and S2 Table contain primer lists.",
        "Figure 1 shows 20 cells per field across 15 fields.",
    ]
    paper_txt = _make_text_with_words(
        n_figures=1,
        n_tables=0,
        total_words=1200,
        stat_sentences=2,
        extra_supp_lines=supp_lines,
    )
    extracted = extract_paper_figures_and_tables(paper_txt)
    assert extracted["main_figures"] == [1]
    assert extracted["main_tables"] == []
    assert len(extracted["supp_figures"]) >= 6
    assert len(extracted["supp_tables"]) >= 2

    txt_path = tmp_path / "paper.txt"
    txt_path.write_text(paper_txt, encoding="utf-8")
    entry_dir = _build_entry(
        tmp_path,
        claim_specs=[
            {"figure_or_table": "Figure 1A"},
            {"figure_or_table": "Figure 1B"},
            {"figure_or_table": "Supplementary Figure 2"},
            {"figure_or_table": "SI Appendix, Fig. S1 B–E"},
        ],
    )
    out = check_entry(entry_dir, text_file=txt_path, fetch=False)
    assert out["result"] == "passed"
    assert out["completeness"]["n_figures"] == 1
    assert out["completeness"]["sparse_flag"] is False


def test_figure_range_and_method_performance_claim_handling() -> None:
    text = "## Results\nFigures 1–3 and Tables 1 and 2 summarize all cohorts.\n"
    extracted = extract_paper_figures_and_tables(text)
    assert extracted["main_figures"] == [1, 2, 3]
    assert extracted["main_tables"] == [1, 2]

    figs, tabs = parse_claim_fig_table_refs("Figures 1a and 2b; Table 1; SI Appendix, Table S1")
    assert figs == {1, 2}
    assert tabs == {1}

    entry = {
        "claims": {
            "claims": [
                {"claim_id": "c1", "locator": {"figure_or_table": "Figure 1A"}},
                {"claim_id": "c2", "locator": {"figure_or_table": "Figure 2B"}},
                {"claim_id": "c3", "claim_kind": "method_performance", "locator": {"figure_or_table": "Figure 3A"}},
                {"claim_id": "c4", "claim_kind": "method_performance", "locator": {"figure_or_table": "Table 1"}},
                {"claim_id": "c5", "claim_kind": "method_performance", "locator": {"figure_or_table": "Table 2"}},
            ]
        }
    }
    comp = check_completeness(entry, text)
    assert comp["n_claims"] == 5
    assert comp["uncovered_figures"] == []
    assert comp["uncovered_tables"] == []
    assert comp["sparse_flag"] is False
    assert comp["severe_sparse_flag"] is False


def test_result_stats_exclude_methods_and_references_sections() -> None:
    text = (
        "# Title\n\n"
        "## Abstract\n"
        "Summary found 50% difference (p = 0.001, n = 10).\n\n"
        "## Results\n"
        "Expression increased 3.2-fold (n = 12, p = 0.002).\n"
        "Survival was higher (HR = 0.45, 95% CI 0.2-0.8, p < 0.01).\n\n"
        "## Materials and Methods\n"
        "Power analysis used n = 100 and p < 0.05 with ANOVA and t-test across 10% bins.\n"
        "Additional method validation ran Mann-Whitney with n = 50 and p = 0.04.\n\n"
        "## References\n"
        "1. Smith J. Prior study with 25% change and p = 0.0001 (n = 200).\n"
    )
    words, stats = count_paper_words_and_result_stats(text)
    assert stats == 2
    assert words < 80


def test_gate_check_and_report_surface_sparse_flag_without_failing_valid_entry(tmp_path: Path) -> None:
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test Bot"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "user@example.org"], check=True)
    (repo / "README.md").write_text("# test\n", encoding="utf-8")
    (repo / "papers").mkdir()
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)

    pmcid = "PMC9876543"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    entry_dir = _build_entry(
        tmp_path / "src_entry",
        name="entry",
        pmcid=pmcid,
        claim_specs=[{"figure_or_table": "Figure 1A"}, {"figure_or_table": "Table 1"}],
    )
    blobs = {f"{folder}/{stem}.yaml": (entry_dir / f"{stem}.yaml").read_bytes() for stem in ("paper", "experiments", "claims")}

    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(repo), str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "Contributor"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "user@example.org"], check=True)
    subprocess.run(["git", "-C", str(work), "checkout", "-qb", "pr-77"], check=True)
    for rel, raw in blobs.items():
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
    subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-qm", "PR 77"], check=True)
    head_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["git", "-C", str(work), "push", "-q", str(remote), "HEAD:refs/pull/77/head"], check=True)
    files = [
        {
            "filename": rel,
            "status": "added",
            "sha": subprocess.check_output(["git", "-C", str(work), "rev-parse", f"HEAD:{rel}"], text=True).strip(),
        }
        for rel in sorted(blobs)
    ]

    sentinel = "UNIQUE_GATE_SENTINEL_TEXT_ABC_123"
    paper_txt = _make_text_with_words(
        n_figures=5,
        n_tables=2,
        total_words=6000,
        stat_sentences=20,
        sentinel_phrase=f"{sentinel} measured in assay.",
    )

    def _stage_sparse(repo_root: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]):
        docs = {name[:-5]: yaml.safe_load(raw_blobs[name].decode("utf-8")) for name in gate.ENTRY_FILES}
        cp_out = {
            "result": "passed",
            "completeness": check_completeness(docs, paper_txt),
        }
        return {"docs": docs, "check_paper": cp_out}, []

    from test_kan187_paper_gate import FakeGitHubAPI

    pr = {
        "number": 77,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001},
        "changed_files": 3,
        "body": f"Paper: {pmcid}\nBlocked: no\n",
    }
    api = FakeGitHubAPI(pr=pr, files=files)
    out = gate.run_check(
        api, repo, 77, "pull_request_target",
        expected_sha=head_sha, remote_url=str(remote), allow_local_remote=True, stage_runner=_stage_sparse,
    )
    assert out is not None
    # Extreme sparse new research entry routes to suggest (never flag/needs-owner), with actionable numeric details.
    assert out["verdict"] == "suggest"
    summary = gate.decode_summary(out["summary_b64"])
    assert summary["completeness"]["sparse_flag"] is True
    assert summary["completeness"]["severe_sparse_flag"] is True
    assert summary["completeness"]["uncovered_figures"] == [2, 3, 4, 5]
    assert summary["completeness"]["uncovered_tables"] == [2]

    gate.run_report(api, 77, out["verdict"], head_sha, pmcid, out["summary_b64"])
    assert api.labels == ["suggestion"]
    comment_body = api.issue_comments[0]["body"]
    assert "**Entry needs fuller coverage before merge**" in comment_body
    assert "**Needs owner review**" not in comment_body
    assert "**Paper gate passed and merged**" not in comment_body
    assert "a4b-approve" not in comment_body
    assert "0.40 claims/figure, below 1.00" in comment_body
    assert "uncovered main figure(s): 2, 3, 4, 5" in comment_body
    assert "uncovered main table(s): 2" in comment_body
    assert "Completeness: 2 claim(s), 5 main figure(s), 2 main table(s)" in comment_body
    assert "uncovered: figures 2, 3, 4, 5; tables 2 (advisory: sparse entry)." in comment_body
    assert sentinel not in comment_body

    # Mild sparse new research entry (cpf >= 1.0, < 1.5) still merges cleanly with advisory summary.
    mild_entry_dir = _build_entry(
        tmp_path / "src_mild",
        name="entry",
        pmcid=pmcid,
        claim_specs=[{"figure_or_table": "Figure 1A"} for _ in range(5)] + [{"figure_or_table": "Table 1"}],
    )
    mild_blobs = {
        f"{folder}/{stem}.yaml": (mild_entry_dir / f"{stem}.yaml").read_bytes()
        for stem in ("paper", "experiments", "claims")
    }
    work_mild = tmp_path / "work_mild"
    remote_mild = tmp_path / "remote_mild.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(remote_mild)], check=True)
    subprocess.run(["git", "clone", "-q", str(repo), str(work_mild)], check=True)
    subprocess.run(["git", "-C", str(work_mild), "config", "user.name", "Contributor"], check=True)
    subprocess.run(["git", "-C", str(work_mild), "config", "user.email", "user@example.org"], check=True)
    subprocess.run(["git", "-C", str(work_mild), "checkout", "-qb", "pr-78"], check=True)
    for rel, raw in mild_blobs.items():
        p = work_mild / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
    subprocess.run(["git", "-C", str(work_mild), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(work_mild), "commit", "-qm", "PR 78"], check=True)
    head_mild = subprocess.check_output(["git", "-C", str(work_mild), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["git", "-C", str(work_mild), "push", "-q", str(remote_mild), "HEAD:refs/pull/78/head"], check=True)
    files_mild = [
        {"filename": rel, "status": "added", "sha": subprocess.check_output(["git", "-C", str(work_mild), "rev-parse", f"HEAD:{rel}"], text=True).strip()}
        for rel in sorted(mild_blobs)
    ]
    pr_mild = {**pr, "number": 78, "head": {"sha": head_mild}}
    api_mild = FakeGitHubAPI(pr=pr_mild, files=files_mild)
    out_mild = gate.run_check(
        api_mild, repo, 78, "pull_request_target",
        expected_sha=head_mild, remote_url=str(remote_mild), allow_local_remote=True, stage_runner=_stage_sparse,
    )
    assert out_mild is not None and out_mild["verdict"] == "merge"
    mild_summary = gate.decode_summary(out_mild["summary_b64"])
    assert mild_summary["completeness"]["sparse_flag"] is True
    assert mild_summary["completeness"]["severe_sparse_flag"] is False
    gate.run_report(api_mild, 78, out_mild["verdict"], head_mild, pmcid, out_mild["summary_b64"], merge_result="success")
    assert api_mild.labels == ["checked"]
    mild_body = api_mild.issue_comments[0]["body"]
    assert "**Paper gate passed and merged**" in mild_body
    assert "uncovered: figures 2, 3, 4, 5; tables 2 (advisory: sparse entry)." in mild_body
    assert sentinel not in mild_body

    # Non-sparse valid entry still auto-merges cleanly and shows completeness summary.
    brief_txt = _make_text_with_words(n_figures=1, n_tables=1, total_words=1000, stat_sentences=3)

    def _stage_ok_brief(repo_root: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]):
        docs = {name[:-5]: yaml.safe_load(raw_blobs[name].decode("utf-8")) for name in gate.ENTRY_FILES}
        cp_out = {
            "result": "passed",
            "completeness": check_completeness(docs, brief_txt),
        }
        return {"docs": docs, "check_paper": cp_out}, []

    api_ok = FakeGitHubAPI(pr=pr, files=files)
    out_ok = gate.run_check(
        api_ok, repo, 77, "pull_request_target",
        expected_sha=head_sha, remote_url=str(remote), allow_local_remote=True, stage_runner=_stage_ok_brief,
    )
    assert out_ok is not None
    assert out_ok["verdict"] == "merge"
    gate.run_report(api_ok, 77, out_ok["verdict"], head_sha, pmcid, out_ok["summary_b64"], merge_result="success")
    assert api_ok.labels == ["checked"]
    assert "Completeness: 2 claim(s), 1 main figure(s), 1 main table(s)" in api_ok.issue_comments[0]["body"]
    assert "advisory: sparse" not in api_ok.issue_comments[0]["body"]
    assert "flagged as sparse" not in api_ok.issue_comments[0]["body"]


def test_gate_edit_and_approved_suggestion_on_sparse_entry_auto_merge(tmp_path: Path) -> None:
    import subprocess
    from test_kan187_paper_gate import FakeGitHubAPI

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test Bot"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "user@example.org"], check=True)
    (repo / "README.md").write_text("# test\n", encoding="utf-8")
    (repo / "papers").mkdir()
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)

    pmcid = "PMC9876543"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    entry_dir = _build_entry(
        tmp_path / "src_entry",
        name="entry",
        pmcid=pmcid,
        claim_specs=[{"figure_or_table": "Figure 1A"}, {"figure_or_table": "Table 1"}],
    )
    orig_blobs = {
        f"{folder}/{stem}.yaml": (entry_dir / f"{stem}.yaml").read_bytes()
        for stem in ("paper", "experiments", "claims")
    }
    for rel, raw in orig_blobs.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", f"Add paper {pmcid} (#1)"], check=True)
    add_commit = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    commit_pulls = {
        add_commit: [
            {"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": add_commit, "user": {"login": "alice-bio", "id": 1001}},
        ]
    }

    sparse_txt = _make_text_with_words(n_figures=5, n_tables=2, total_words=6000, stat_sentences=20)

    def _stage_sparse(repo_root: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]):
        docs = {name[:-5]: yaml.safe_load(raw_blobs[name].decode("utf-8")) for name in gate.ENTRY_FILES}
        return {"docs": docs, "check_paper": {"result": "passed", "completeness": check_completeness(docs, sparse_txt)}}, []

    def _push_pr(pr_num: int, rel: str, new_bytes: bytes):
        remote = tmp_path / f"remote_{pr_num}.git"
        work = tmp_path / f"work_{pr_num}"
        subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(remote)], check=True)
        subprocess.run(["git", "clone", "-q", str(repo), str(work)], check=True)
        subprocess.run(["git", "-C", str(work), "config", "user.name", "Contributor"], check=True)
        subprocess.run(["git", "-C", str(work), "config", "user.email", "user@example.org"], check=True)
        subprocess.run(["git", "-C", str(work), "checkout", "-qb", f"pr-{pr_num}"], check=True)
        (work / rel).write_bytes(new_bytes)
        subprocess.run(["git", "-C", str(work), "add", rel], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-qm", f"PR {pr_num}"], check=True)
        head_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
        subprocess.run(["git", "-C", str(work), "push", "-q", str(remote), f"HEAD:refs/pull/{pr_num}/head"], check=True)
        blob_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", f"HEAD:{rel}"], text=True).strip()
        return str(remote), head_sha, [{"filename": rel, "status": "modified", "sha": blob_sha}]

    # 1. Own edit PR fixing a comment/typo in paper.yaml on an already-sparse entry -> merge (not flag).
    edited_paper = orig_blobs[f"{folder}/paper.yaml"] + b"# typo fix\n"
    r_edit, sha_edit, files_edit = _push_pr(81, f"{folder}/paper.yaml", edited_paper)
    pr_edit = {
        "number": 81, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_edit},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 1, "body": f"Paper: {pmcid}\nBlocked: no\n",
    }
    api_edit = FakeGitHubAPI(pr=pr_edit, files=files_edit, commit_pulls=commit_pulls)
    out_edit = gate.run_check(
        api_edit, repo, 81, "pull_request_target",
        expected_sha=sha_edit, remote_url=r_edit, allow_local_remote=True, stage_runner=_stage_sparse,
    )
    assert out_edit is not None
    assert out_edit["verdict"] == "merge"
    assert gate.decode_summary(out_edit["summary_b64"])["mode"] == "edit"
    gate.run_report(api_edit, 81, out_edit["verdict"], sha_edit, pmcid, out_edit["summary_b64"], merge_result="success")
    assert "Completeness: 2 claim(s), 5 main figure(s), 2 main table(s)" in api_edit.issue_comments[0]["body"]

    # 2. Third-party suggestion PR on sparse entry: unapproved -> suggest (not flag), approved -> merge.
    edited_claims = orig_blobs[f"{folder}/claims.yaml"] + b"# clarification\n"
    r_sug, sha_sug, files_sug = _push_pr(82, f"{folder}/claims.yaml", edited_claims)
    pr_sug = {
        "number": 82, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_sug},
        "user": {"login": "bob-bio", "id": 2002}, "changed_files": 1, "body": f"Paper: {pmcid}\nBlocked: no\n",
    }
    api_sug = FakeGitHubAPI(pr=pr_sug, files=files_sug, commit_pulls=commit_pulls)
    out_sug = gate.run_check(
        api_sug, repo, 82, "pull_request_target",
        expected_sha=sha_sug, remote_url=r_sug, allow_local_remote=True, stage_runner=_stage_sparse,
    )
    assert out_sug is not None
    assert out_sug["verdict"] == "suggest"
    assert gate.decode_summary(out_sug["summary_b64"])["mode"] == "suggestion"
    gate.run_report(api_sug, 82, out_sug["verdict"], sha_sug, pmcid, out_sug["summary_b64"])
    assert "Completeness: 2 claim(s), 5 main figure(s), 2 main table(s)" in api_sug.issue_comments[-1]["body"]
    assert "uncovered: figures 2, 3, 4, 5; tables 2 (advisory: sparse entry)." in api_sug.issue_comments[-1]["body"]

    comments = {
        401: {
            "id": 401,
            "user": {"login": "alice-bio", "id": 1001},
            "body": f"a4b-approve {sha_sug}",
            "created_at": "2026-12-05T12:00:00Z",
            "updated_at": "2026-12-05T12:00:00Z",
        }
    }
    api_app = FakeGitHubAPI(pr=pr_sug, files=files_sug, comments=comments, commit_pulls=commit_pulls)
    out_app = gate.run_check(
        api_app, repo, 82, "issue_comment",
        comment_id=401, remote_url=r_sug, allow_local_remote=True, stage_runner=_stage_sparse,
    )
    assert out_app is not None
    assert out_app["verdict"] == "merge"
    assert gate.decode_summary(out_app["summary_b64"])["mode"] == "suggestion"
    gate.run_report(api_app, 82, out_app["verdict"], sha_sug, pmcid, out_app["summary_b64"], merge_result="success")
    assert "Completeness: 2 claim(s), 5 main figure(s), 2 main table(s)" in api_app.issue_comments[-1]["body"]


def test_format_completeness_summary_coerces_untrusted_fields() -> None:
    rendered = gate._format_completeness_summary({
        "status": "checked",
        "n_claims": "@attacker",
        "n_figures": 3.0,
        "n_tables": True,
        "word_count": "1500",
        "result_stat_sentences": float("nan"),
        "uncovered_figures": [2, "4", "@evil", False],
        "uncovered_tables": ["bad", 1],
        "sparse_flag": "false",
    })
    assert rendered is not None
    assert "@attacker" not in rendered
    assert "@evil" not in rendered
    assert "Completeness: 0 claim(s), 3 main figure(s), 0 main table(s), ~1500 words, 0 quantitative result sentence(s)" in rendered
    assert "uncovered: figures 2, 4; tables 1" in rendered
    assert "advisory: sparse" not in rendered
    assert "flagged as sparse" not in rendered


def test_supplementary_chaining_compound_prefixes_and_plural_heading() -> None:
    text = (
        "## Results\n"
        "Supplementary Fig. 1 and Fig. 2 show controls.\n"
        "Supplementary Fig. 3, Fig. 4, & Fig. 5 were consistent.\n"
        "Supplementary Information, Fig. 6 confirmed the trend.\n"
        "Fig. S1 and Fig. 1 showed the primary readout.\n"
        "## Supplementary Materials\n"
        "Fig. 7 and Table 3 summarize supplementary batches.\n"
    )
    extracted = extract_paper_figures_and_tables(text)
    assert extracted["main_figures"] == [1]
    assert extracted["main_tables"] == []
    assert {"supp-1", "supp-2", "supp-3", "supp-4", "supp-5", "supp-6", "supp-7", "S1"} <= set(extracted["supp_figures"])
    assert "supp-3" in extracted["supp_tables"]


def test_jats_bracket_labels_prevent_prose_figure_and_table_inflation() -> None:
    text = (
        "# Paper\n\n"
        "## Introduction\n"
        "The workflow was adapted from Fig. 12 of prior work.\n\n"
        "## Results\n"
        "[Figure 1]\n"
        "Measurement in Figure 1 shows phenotype A.\n\n"
        "[Figure 2]\n"
        "Measurement in Figure 2 shows phenotype B.\n\n"
        "Supplementary Fig. 1 and Fig. 2 confirmed baseline controls.\n\n"
        "## Materials and Methods\n"
        "Primer sequences are listed in Table 1 and Table 2.\n\n"
        "## Discussion\n"
        "Unlike data not shown in Fig. 4, our results hold.\n"
    )
    extracted = extract_paper_figures_and_tables(text)
    assert extracted["main_figures"] == [1, 2]
    assert extracted["main_tables"] == []
    assert {"supp-1", "supp-2"} <= set(extracted["supp_figures"])


def test_numbered_headings_acknowledgments_and_structured_abstract_stats() -> None:
    text = (
        "# Paper Title\n\n"
        "## Abstract\n"
        "### Background\n"
        "Prior cohort showed 15% difference (p = 0.04, n = 10).\n"
        "### Results\n"
        "Abstract summary found 40% increase (p = 0.001, n = 12).\n"
        "### Conclusions\n"
        "Findings support hypothesis.\n\n"
        "## 1. Introduction\n"
        "Baseline rate was 10% (n = 50).\n\n"
        "## 2. Materials and Methods\n"
        "Samples were analyzed by ANOVA (n = 200, p < 0.05).\n\n"
        "## 3. Results\n"
        "Assay A increased 3.0-fold (n = 12, p = 0.002).\n"
        "Assay B increased 2.5-fold (n = 15, p = 0.004).\n\n"
        "## 4. Discussion and Conclusions\n"
        "Comparing 25% difference with earlier n = 30 cohorts.\n\n"
        "## Acknowledgments\n"
        "We thank staff; 100% funded by grant.\n\n"
        "## Authors' Contributions\n"
        "Author A analyzed 50% of samples (n = 40).\n\n"
        "## 5. References\n"
        "1. Author B. Prior 20% shift (p = 0.0001, n = 99).\n"
    )
    _, stats = count_paper_words_and_result_stats(text)
    assert stats == 2

    # Structured abstract ### Results followed by ## Main (no explicit body ## Results heading)
    main_text = (
        "# Structured Abstract Paper\n\n"
        "## Abstract\n"
        "### Background\n"
        "Background note.\n"
        "### Results\n"
        "Abstract result showed 30% change (p = 0.01, n = 10).\n"
        "### Conclusions\n"
        "Brief conclusion.\n\n"
        "## Main\n"
        + "\n".join(
            f"Cohort {i} showed 45% elevation (t(18) = 3.2, p = 0.004, n = 20)."
            for i in range(1, 7)
        )
        + "\n"
    )
    _, main_stats = count_paper_words_and_result_stats(main_text)
    assert main_stats == 6


def test_roman_numerals_parenthesized_numbers_and_linear_scan_performance() -> None:
    import time

    text = (
        "## Results\n"
        "Figure I and Figure IV show primary phenotypes, while Figure in prose is ignored.\n"
        "In this figure I show nothing numbered.\n"
        "Table II and Tables IX-XI summarize cohorts.\n"
        "Fig. (1) and Table (2) and Figs. (5)-(6) present panels.\n"
    )
    extracted = extract_paper_figures_and_tables(text)
    assert extracted["main_figures"] == [1, 4, 5, 6]
    assert extracted["main_tables"] == [2, 9, 10, 11]

    figs, tabs = parse_claim_fig_table_refs("Figure I; Table IV; Fig. (2)")
    assert figs == {1, 2}
    assert tabs == {4}

    adversarial_a = "Figure 1 " * 7000  # ~63 KB
    adversarial_b = "[Figure 1 " + ("x " * 31500) + "]"
    t0 = time.perf_counter()
    res_a = extract_paper_figures_and_tables(adversarial_a)
    res_b = extract_paper_figures_and_tables(adversarial_b)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res_a["main_figures"] == [1]
    assert res_b["main_figures"] == [1]
    assert elapsed_ms < 2000.0
    assert extract_paper_figures_and_tables("In this figure I show nothing numbered.\n")["main_figures"] == []


def test_uncovered_figures_alone_do_not_flag_text_resting_or_rich_entries() -> None:
    # Text-resting claims (no figure_or_table) across 6 figures -> not sparse.
    text_lines = ["# Synthetic Paper", "", "## Abstract", "Short abstract.", "", "## Results"]
    for f in range(1, 7):
        text_lines.append(f"## Subsection {f}")
        text_lines.append(" ".join(["synthetic assay observation"] * 120) + ".")
        text_lines.extend(["", f"[Figure {f}]", f"Caption {f}.", ""])
    text_6 = "\n".join(text_lines) + "\n"
    text_claims = [
        {"claim_id": f"c{i}", "rests_on": "text", "locator": {"section": "Results", "quote": "synthetic assay"}}
        for i in range(15)
    ]
    comp_text = check_completeness({"claims": {"claims": text_claims}}, text_6)
    assert comp_text["n_figures"] == 6
    assert comp_text["n_claims"] == 15
    assert comp_text["claims_per_figure"] == 2.5
    assert comp_text["uncovered_figures"] == [1, 2, 3, 4, 5, 6]
    assert comp_text["sparse_flag"] is False
    assert comp_text["reasons"] == []

    # Rich entry with 44 claims across 7 figures and 8 tables, 4 figures uncovered -> not sparse.
    rich_lines = ["# Rich Paper", "", "## Methods", "Device in Figure 1.", "", "## Results"]
    rich_lines.extend([f"[Figure {f}]\nCaption {f}.\n" for f in range(1, 8)])
    rich_lines.extend([f"[Table {t}]\nTable caption {t}.\n" for t in range(1, 9)])
    rich_text = "\n".join(rich_lines) + "\n"
    fots = ["Figure 2"] * 10 + ["Figure 3"] * 10 + ["Figure 4"] * 10 + ["Table 6"] * 4 + ["Table 7"] * 5 + ["Table 8"] * 5
    rich_claims = [
        {"claim_id": f"r{i}", "rests_on": "both", "locator": {"section": "Results", "figure_or_table": f}}
        for i, f in enumerate(fots)
    ]
    comp_rich = check_completeness({"claims": {"claims": rich_claims}}, rich_text)
    assert comp_rich["n_figures"] == 7
    assert comp_rich["n_claims"] == 44
    assert comp_rich["uncovered_figures"] == [1, 5, 6, 7]
    assert comp_rich["uncovered_tables"] == [1, 2, 3, 4, 5]
    assert comp_rich["sparse_flag"] is False
    assert comp_rich["reasons"] == []


def test_sparse_rule_thresholds_and_lt_four_consistency(tmp_path: Path) -> None:
    def _claims(n: int, fot: str = "Figure 1A") -> dict[str, Any]:
        return {"claims": {"claims": [{"claim_id": f"c{i}", "locator": {"figure_or_table": fot}} for i in range(n)]}}

    # cpf_threshold: 4 figures, 5 claims -> 1.25 < 1.50 -> flagged (kills cpf_threshold_1_0).
    t_4fig = _make_text_with_words(n_figures=4, n_tables=0, total_words=1200, stat_sentences=4)
    c_4_5 = check_completeness(_claims(5), t_4fig)
    assert c_4_5["claims_per_figure"] == 1.25
    assert c_4_5["sparse_flag"] is True
    assert any("below 1.50" in r for r in c_4_5["reasons"])
    assert any("uncovered main figure(s): 2, 3, 4" in r for r in c_4_5["reasons"])

    # cpf_le boundary: 4 figures, 6 claims -> 1.50 exact -> NOT flagged (kills cpf_le).
    c_4_6 = check_completeness(_claims(6), t_4fig)
    assert c_4_6["claims_per_figure"] == 1.5
    assert c_4_6["sparse_flag"] is False

    # cpf_min_figures: 3 figures, 4 claims -> 1.33 < 1.50 -> flagged (kills cpf_min_figures_10); 2 figures, 2 claims -> not cpf.
    t_3fig = _make_text_with_words(n_figures=3, n_tables=0, total_words=1200, stat_sentences=4)
    assert check_completeness(_claims(4), t_3fig)["sparse_flag"] is True
    t_2fig = _make_text_with_words(n_figures=2, n_tables=0, total_words=1200, stat_sentences=4)
    assert check_completeness(_claims(4), t_2fig)["sparse_flag"] is False

    # words_threshold: 1 figure, 4500 words, 3 claims -> flagged; 4 claims -> not flagged.
    t_long = _make_text_with_words(n_figures=1, n_tables=0, total_words=4500, stat_sentences=4)
    c_long_3 = check_completeness(_claims(3), t_long)
    assert c_long_3["word_count"] >= 4000
    assert c_long_3["sparse_flag"] is True
    assert any("word paper" in r for r in c_long_3["reasons"])
    assert check_completeness(_claims(4), t_long)["sparse_flag"] is False

    # figtab_threshold + < 4 consistency: 2 figs + 3 tables = 5, 3 claims -> flagged; 4 claims -> NOT flagged.
    t_figtab = _make_text_with_words(n_figures=2, n_tables=3, total_words=1200, stat_sentences=4)
    c_ft_3 = check_completeness(_claims(3), t_figtab)
    assert c_ft_3["sparse_flag"] is True
    assert any("2 main figure(s) and 3 main table(s)" in r for r in c_ft_3["reasons"])
    assert any("uncovered main table(s): 1, 2, 3" in r for r in c_ft_3["reasons"])
    assert check_completeness(_claims(4), t_figtab)["sparse_flag"] is False

    # stats_threshold: 1 figure, 25 stat sentences, < 4000 words, 3 claims -> flagged; 4 claims -> not flagged.
    t_stats = _make_text_with_words(n_figures=1, n_tables=0, total_words=1200, stat_sentences=25)
    c_st_3 = check_completeness(_claims(3), t_stats)
    assert c_st_3["result_stat_sentences"] >= 20
    assert c_st_3["sparse_flag"] is True
    assert any("quantitative/statistical result sentence(s)" in r for r in c_st_3["reasons"])
    assert check_completeness(_claims(4), t_stats)["sparse_flag"] is False

    # check_entry mark carries non-empty sentence with uncovered figure & table numbers.
    txt_path = tmp_path / "paper.txt"
    txt_path.write_text(_make_text_with_words(n_figures=2, n_tables=3, total_words=4500, stat_sentences=22), encoding="utf-8")
    entry_dir = _build_entry(tmp_path, claim_specs=[{"figure_or_table": "Figure 2A"}])
    out = check_entry(entry_dir, text_file=txt_path, fetch=False)
    assert out["result"] == "passed"
    assert len(out["marks"]) == 1
    mark_sent = out["marks"][0]["sentence"]
    assert "claim(s)" in mark_sent
    assert "uncovered main figure(s): 1" in mark_sent
    assert "uncovered main table(s): 1, 2, 3" in mark_sent


def test_completeness_exception_guard_and_check_paper_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import a4b.check_paper as cp_mod
    import a4b.paper_check_v02 as pc_mod

    # >4300-digit figure number in prose must not crash completeness or check_entry.
    huge_num = "7" * 5000
    text = f"# Synthetic\n\n## Results\n{GROUNDED_QUOTE}\nSee Figure {huge_num} for layout.\n\n[Figure 1]\nCaption.\n"
    txt_path = tmp_path / "paper.txt"
    txt_path.write_text(text, encoding="utf-8")
    entry_dir = _build_entry(tmp_path, claim_specs=[{"figure_or_table": "Figure 1A"}])
    out = check_entry(entry_dir, text_file=txt_path, fetch=False)
    assert out["result"] == "passed"
    assert out["completeness"]["status"] == "checked"
    assert out["completeness"]["main_figures"] == [1]

    # Unexpected exception inside check_completeness must be caught and emit {"status": "error"} with zero paper text.
    def _boom(_entry: dict[str, Any], _text: str | None) -> dict[str, Any]:
        raise RuntimeError("SECRET_PAPER_CANARY_TEXT_DO_NOT_LEAK")

    monkeypatch.setattr(pc_mod, "check_completeness", _boom)
    out_err = check_entry(entry_dir, text_file=txt_path, fetch=False)
    err_stderr = capsys.readouterr().err
    assert out_err["result"] == "passed"
    assert out_err["completeness"] == {"status": "error"}
    assert out_err["marks"] == []
    assert "SECRET_PAPER_CANARY_TEXT_DO_NOT_LEAK" not in json.dumps(out_err)
    assert "SECRET_PAPER_CANARY_TEXT_DO_NOT_LEAK" not in err_stderr

    # check_paper refusal JSON (via _extra_entries -> _refuse) includes completeness: {"status": "not_checked"}.
    bad_dir = tmp_path / "bad_entry"
    bad_dir.mkdir()
    (bad_dir / "paper.yaml").write_text("schema_version: '0.4'\n", encoding="utf-8")
    (bad_dir / "extra.txt").write_text("unexpected\n", encoding="utf-8")
    rc = cp_mod.main([str(bad_dir), "--json"])
    assert rc == 1
    refused = json.loads(capsys.readouterr().out)
    assert refused["result"] == "refused"
    assert refused["completeness"] == {"status": "not_checked"}


def test_flat_jats_structured_abstract_results_subsections_and_caption_titles() -> None:
    # Flat ## structured abstract before ## Introduction.
    flat_abs = (
        "# Synthetic title\n\n"
        "## Background\nSynthetic background.\n\n"
        "## Results\n"
        + "".join(f"Widget {i} rose 40% (p = 0.01, n = 9).\n" for i in range(5))
        + "\n## Conclusions\nSynthetic conclusion.\n\n"
        "## Introduction\nSynthetic introduction.\n\n"
        "## Results\nBody text without numbers.\n\n"
        "## Discussion\nSynthetic discussion.\n"
    )
    assert count_paper_words_and_result_stats(flat_abs)[1] == 0

    # Flat ## structured abstract followed by ## Main (no body ## Results).
    flat_abs_main = (
        "# Title\n\n## Abstract\n\n## Background\nNote.\n\n"
        "## Results\nAbstract stat 40% (p = 0.01, n = 9).\n\n"
        "## Conclusions\nDone.\n\n## Main\n"
        + "".join(f"Main {i} rose 25% (p = 0.02, n = 11).\n" for i in range(4))
    )
    assert count_paper_words_and_result_stats(flat_abs_main)[1] == 4

    # Results subsection titled 'Statistical analysis' (flat ## and nested ###) resumes Results.
    flat_sub = (
        "## Results\n"
        + "".join(f"Gadget {i} rose 40% (p = 0.01, n = 9).\n\n" for i in range(3))
        + "## Statistical analysis\nMethod note 50% (n = 8).\n\n"
        "## Synthetic subsection two\n"
        + "".join(f"Gizmo {i} rose 40% (p = 0.01, n = 9).\n\n" for i in range(10))
        + "## Discussion\nDiscussion 60% (n = 5).\n"
    )
    assert count_paper_words_and_result_stats(flat_sub)[1] == 13

    nested_sub = (
        "## Results\n"
        "Arose 20% (n = 5).\n\n"
        "### Summary\nSummary 10% (n = 5).\n\n"
        "### Statistical analysis\nANOVA p < 0.05.\n\n"
        "### Cohort B\nB rose 30% (n = 6).\n\n"
        "## Materials and Methods\nMethod 50% (n = 10).\n\n"
        "## RNA sequencing\nSub-method 80% (n = 10).\n"
    )
    assert count_paper_words_and_result_stats(nested_sub)[1] == 2

    # Caption titles in Discussion must NOT switch Discussion back to Results.
    disc_captions = (
        "## Results\nMain finding differed (p = 0.002).\n\n"
        "## Discussion\nDiscussion note 30% (n = 8).\n\n"
        "[Figure 1]\n## Results of assay A\nCaption showed 40% increase (p = 0.01, n = 10).\n\n"
        "[Figure 2]\n**Figure 2. Results of assay B.**\nCaption showed 50% increase (n = 12).\n\n"
        "## Figure 3. Results of assay C\nCaption showed 60% increase (n = 14).\n"
    )
    assert count_paper_words_and_result_stats(disc_captions)[1] == 1

    # Unprefixed heading, MD results heading with subtitle, abstract nesting, intro reset, discussion, pvalue-only, and Acknowledgments.
    assert count_paper_words_and_result_stats(
        "## Main\nBaseline 10% (n = 5).\n\nResults\n\nGadget rose 40% (p = 0.01, n = 9).\n"
    )[1] == 1
    assert count_paper_words_and_result_stats(
        "## Main\nBaseline 10% (n = 5).\n\n## Experimental Results\nGadget rose 40% (n = 9).\n"
    )[1] == 1
    assert count_paper_words_and_result_stats(
        "## Abstract\n### Results\nAbstract 30% (p = 0.01, n = 10).\n\n## Discussion\nEnd.\n"
    )[1] == 0
    assert count_paper_words_and_result_stats(
        "## Introduction\nIntro.\n\n## Cohort overview\nWidget rose 40% (p = 0.01, n = 9).\n"
    )[1] == 1
    assert count_paper_words_and_result_stats(
        "## Main\nMain rose 40% (p = 0.01, n = 9).\n\n## Discussion\nDiscuss 50% (n = 8).\n"
    )[1] == 1
    body_then_res = "## Main\nIntro 10% (n = 5).\n\n## Results\nTreatment differed (p = 0.002).\n"
    assert count_paper_words_and_result_stats(body_then_res)[1] == 1
    no_res_ack = "## Main\nCohort shifted 25% (n = 10).\n\n## Acknowledgments\nGrant funded 100% of effort (n = 4).\n"
    assert count_paper_words_and_result_stats(no_res_ack)[1] == 1


def test_figure_parsing_supplementary_heading_zero_whitespace_and_guards() -> None:
    # [Figure N] / [Table N] floats after ## Supplementary Material without caption titles.
    floats_after_supp = (
        "## Results\nSynthetic results.\n\n## Discussion\nSynthetic end.\n\n"
        "## Supplementary Material\nSynthetic files.\n\n"
        "[Figure 1]\nCaption one.\n\n[Figure 2]\nCaption two.\n\n[Figure 3]\nCaption three.\n\n[Table 1]\nCaption.\n"
    )
    ex_floats = extract_paper_figures_and_tables(floats_after_supp)
    assert ex_floats["main_figures"] == [1, 2, 3]
    assert ex_floats["main_tables"] == [1]

    # Zero-whitespace forms without false positives on TableS1 / Fig.S1.
    zw = (
        "## Results\n"
        "See Fig.3B, Figure3, Table1, Fig.(4), Fig.S1, and TableS2.\n"
    )
    ex_zw = extract_paper_figures_and_tables(zw)
    assert ex_zw["main_figures"] == [3, 4]
    assert ex_zw["main_tables"] == [1]
    assert ex_zw["supp_figures"] == ["S1"]
    assert ex_zw["supp_tables"] == ["S2"]

    # Prose-only text (no bracket labels) to pin supplementary exclusions, spans, max number, and numeric guards.
    prose = (
        "## Results\n"
        "Extended Data Fig. 2 and S1 Fig and S2 Table and Figure 1—figure supplement 1 were controls.\n"
        "Supplementary Fig. 3 was normal, and in a separate experiment Figure 4 was main.\n"
        "Figures 1-30 spanned many panels, while Figure 120 and Figure 50% and Figure 2.5 are not main.\n"
        "Gene\tFigure 8\tTable 9\n"
        "## Supplementary Materials\n"
        "Fig. 7 summarizes supplementary batches.\n"
        "## Results\n"
        "Figure 5 showed the second main phenotype.\n"
        "## References\n"
        "1. Author A. Prior Figure 9 and Table 8.\n"
    )
    ex_prose = extract_paper_figures_and_tables(prose)
    assert ex_prose["main_figures"] == [1, 4, 5, 30]
    assert ex_prose["main_tables"] == []
    assert "supp-2" in ex_prose["supp_figures"]
    assert "S1" in ex_prose["supp_figures"]
    assert "1-supp" in ex_prose["supp_figures"]
    assert "supp-7" in ex_prose["supp_figures"]
    assert "S2" in ex_prose["supp_tables"]


def test_gate_new_with_data_suggest_and_real_staged_check_paper_with_completeness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from a4b.registry import Registry
    import a4b.compiler as compiler_mod
    import a4b.normaliser as norm_mod
    import a4b.site as site_mod
    from test_kan187_paper_gate import FakeGitHubAPI

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test Bot"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "user@example.org"], check=True)
    (repo / "README.md").write_text("# test\n", encoding="utf-8")
    (repo / "papers").mkdir()
    (repo / "scripts").mkdir()
    (repo / "scripts" / "check_path_leaks.py").write_text("# stub\n", encoding="utf-8")
    (repo / "imports" / "open_targets_open_core" / "MONDO_0001734").mkdir(parents=True)
    (repo / "imports" / "open_targets_open_core" / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)

    pmcid = "PMC9876544"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    entry_dir = _build_entry(
        tmp_path / "src_entry",
        name="entry",
        pmcid=pmcid,
        claim_specs=[{"figure_or_table": "Figure 1A"}, {"figure_or_table": "Table 1"}],
    )
    from test_kan199_data_gate import _sample_data_bytes

    data_bytes, _ = _sample_data_bytes(tmp_path, pmcid=pmcid, contributor="alice-bio", contributor_id=1001)
    blobs = {
        f"{folder}/{stem}.yaml": (entry_dir / f"{stem}.yaml").read_bytes()
        for stem in ("paper", "experiments", "claims")
    }
    blobs[f"{folder}/data.yaml"] = data_bytes

    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(repo), str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "Contributor"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "user@example.org"], check=True)
    subprocess.run(["git", "-C", str(work), "checkout", "-qb", "pr-88"], check=True)
    for rel, raw in blobs.items():
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
    subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-qm", "PR 88"], check=True)
    head_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["git", "-C", str(work), "push", "-q", str(remote), "HEAD:refs/pull/88/head"], check=True)
    files = [
        {"filename": rel, "status": "added", "sha": subprocess.check_output(["git", "-C", str(work), "rev-parse", f"HEAD:{rel}"], text=True).strip()}
        for rel in sorted(blobs)
    ]

    paper_txt = _make_text_with_words(n_figures=4, n_tables=1, total_words=5000, stat_sentences=12)
    staged_txt = tmp_path / "staged_paper.txt"
    staged_txt.write_text(paper_txt, encoding="utf-8")

    real_run = subprocess.run

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd and cmd[0] == "git":
            return real_run(cmd, **kwargs)
        joined = " ".join(cmd)
        if "check-paper" in cmd:
            target = Path(cmd[cmd.index("check-paper") + 1])
            cp_res = check_entry(target, text_file=staged_txt, fetch=False)
            cp_res["text_source"] = "fetched"
            cp_res["identity"] = "checked against the article's own identifiers"
            cp_res["licence"] = "checked against Europe PMC"
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(cp_res), stderr="")
        if "check-data" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"passed": True, "not_checked": False, "orphaned_claims": []}), stderr="")
        if "check_path_leaks.py" in joined:
            n_files = sum(1 for tok in cmd if tok.endswith(".yaml"))
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"scanned_count": n_files, "skipped_count": 0, "hits": []}), stderr="")
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls_, *a, **kw: object()))
    monkeypatch.setattr(norm_mod, "view_entry", lambda *a, **kw: {})
    monkeypatch.setattr(site_mod, "claims_map_input", lambda *a, **kw: ([], [], []))
    monkeypatch.setattr(site_mod, "claims_map", lambda *a, **kw: {})
    monkeypatch.setattr(compiler_mod, "materialize_open_core_views", lambda *a, **kw: None)
    monkeypatch.setattr(site_mod, "export_site_data", lambda *a, **kw: None)
    monkeypatch.setattr(gate, "_run_site_build_dry_run", lambda *a, **kw: None)

    pr = {
        "number": 88, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 4, "body": f"Paper: {pmcid}\nBlocked: no\n",
    }
    api = FakeGitHubAPI(pr=pr, files=files)
    # Real _stage_and_check_entry (stage_runner=None) + new_with_data + extreme sparse entry -> verdict suggest.
    out = gate.run_check(api, repo, 88, "pull_request_target", expected_sha=head_sha, remote_url=str(remote), allow_local_remote=True)
    assert out is not None
    assert out["verdict"] == "suggest"
    summary = gate.decode_summary(out["summary_b64"])
    assert summary["mode"] == "new_with_data"
    assert summary["completeness"]["sparse_flag"] is True
    assert summary["completeness"]["severe_sparse_flag"] is True
    assert summary["completeness"]["uncovered_figures"] == [2, 3, 4]
    gate.run_report(api, 88, out["verdict"], head_sha, pmcid, out["summary_b64"])
    assert api.labels == ["suggestion"]
    assert "uncovered: figures 2, 3, 4 (advisory: sparse entry)." in api.issue_comments[0]["body"]
    assert "**Entry needs fuller coverage before merge**" in api.issue_comments[0]["body"]

    # Mild sparse new_with_data (5 claims / 4 figures -> cpf=1.25) merges cleanly with advisory suffix.
    def _stage_mild(repo_root: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]):
        docs = {name[:-5]: yaml.safe_load(raw_blobs[name].decode("utf-8")) for name in (*gate.ENTRY_FILES, "data.yaml")}
        orig = docs["claims"]["claims"]
        docs["claims"]["claims"] = [orig[0], orig[1], orig[0], orig[0], orig[0]]
        return {"docs": docs, "check_paper": {"result": "passed", "completeness": check_completeness(docs, paper_txt)}}, []

    api_mild = FakeGitHubAPI(pr=pr, files=files)
    out_mild = gate.run_check(
        api_mild, repo, 88, "pull_request_target",
        expected_sha=head_sha, remote_url=str(remote), allow_local_remote=True, stage_runner=_stage_mild,
    )
    assert out_mild is not None and out_mild["verdict"] == "merge"
    gate.run_report(api_mild, 88, out_mild["verdict"], head_sha, pmcid, out_mild["summary_b64"], merge_result="success")
    assert api_mild.labels == ["checked"]
    assert "uncovered: figures 2, 3, 4 (advisory: sparse entry)." in api_mild.issue_comments[0]["body"]

    # Non-checked status formats as None.
    assert gate._format_completeness_summary({"status": "not_checked", "n_claims": 1}) is None
    assert gate._format_completeness_summary({"status": "error", "n_claims": 1}) is None

    # Gate omits completeness summary when status != "checked", and preserves it when flagged by body rules.
    def _stage_not_checked(repo_root: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]):
        docs = {name[:-5]: yaml.safe_load(raw_blobs[name].decode("utf-8")) for name in (*gate.ENTRY_FILES, "data.yaml")}
        return {"docs": docs, "check_paper": {"result": "passed", "completeness": {"status": "not_checked", "n_claims": 9}}}, []

    api_nc = FakeGitHubAPI(pr=pr, files=files)
    out_nc = gate.run_check(
        api_nc, repo, 88, "pull_request_target",
        expected_sha=head_sha, remote_url=str(remote), allow_local_remote=True, stage_runner=_stage_not_checked,
    )
    assert out_nc is not None
    assert "completeness" not in gate.decode_summary(out_nc["summary_b64"])

    def _stage_checked(repo_root: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]):
        docs = {name[:-5]: yaml.safe_load(raw_blobs[name].decode("utf-8")) for name in (*gate.ENTRY_FILES, "data.yaml")}
        return {"docs": docs, "check_paper": {"result": "passed", "completeness": check_completeness(docs, paper_txt)}}, []

    pr_blocked_flag = {**pr, "body": f"Paper: {pmcid}\nBlocked: manual check\n"}
    api_flg = FakeGitHubAPI(pr=pr_blocked_flag, files=files)
    out_flg = gate.run_check(
        api_flg, repo, 88, "pull_request_target",
        expected_sha=head_sha, remote_url=str(remote), allow_local_remote=True, stage_runner=_stage_checked,
    )
    assert out_flg is not None
    assert out_flg["verdict"] == "flag"
    assert gate.decode_summary(out_flg["summary_b64"])["completeness"]["status"] == "checked"


def test_hostile_canary_never_leaks_into_completeness_mark_summary_or_comment(tmp_path: Path) -> None:
    import re
    import subprocess
    from test_kan187_paper_gate import FakeGitHubAPI

    canary = "QZXCANARY_R3"
    templates = [
        r"entry reports \d+ claim\(s\) across \d+ main figure\(s\) \(\d+\.\d\d claims/figure, below 1\.50\)",
        r"entry reports only \d+ claim\(s\) for an approximately \d+-word paper",
        r"entry reports only \d+ claim\(s\) for \d+ main figure\(s\) and \d+ main table\(s\)",
        r"entry reports only \d+ claim\(s\) across \d+ quantitative/statistical result sentence\(s\)",
        r"uncovered main figure\(s\): \d+(, \d+)*",
        r"uncovered main table\(s\): \d+(, \d+)*",
    ]
    pad = " ".join(["neutral filler words for the synthetic paper body"] * 1300)
    lines = [
        f"# {canary}title Synthetic", "", "## Abstract", GROUNDED_QUOTE, "",
        "## Results", GROUNDED_QUOTE,
        f"## {canary}a Figure 3 shows that the widget doubled (p = 0.01, n = 8).",
        f'A caption says "Fig. 2" {canary}b was labelled (Fig. 2B, "Fig. 6 {canary}x").',
        "[Figure 1]", f"[Figure 2 {canary}c with a long suffix]", f"[Figure {canary}d]",
        f"[Fig. 3. {canary}e]", "[Figure 4]", "[Figure 5]", f"[Figure 6-figure supplement 1 {canary}g]", "[Figure 6]",
        f"[Table IV {canary}f]", "[Table 1]", f"Table S1 {canary}h and Supplementary Fig. 7 {canary}k.",
    ]
    lines += [f"Assay {i} {canary}s{i} rose 42% (t(18) = 3.4, p = 0.003, n = 20)." for i in range(25)]
    lines += [pad + ".", "", "## Methods", f"{canary}m n = 5.", "", "## References", f"1. {canary}r Fig. 9."]
    text = "\n".join(lines) + "\n"

    entry_dir = _build_entry(
        tmp_path / "src",
        pmcid="PMC9876545",
        claim_specs=[{"figure_or_table": f"Figure 1A {canary}i"}, {"figure_or_table": f"Table 1 {canary}j"}],
    )
    tf = tmp_path / "paper.txt"
    tf.write_text(text, encoding="utf-8")
    out = check_entry(entry_dir, text_file=tf, fetch=False)
    comp = out["completeness"]
    marks = [m for m in out["marks"] if m["mark"] == "sparse_entry"]
    assert comp["sparse_flag"] is True and len(marks) == 1
    for r in comp["reasons"]:
        assert any(re.fullmatch(t, r) for t in templates), r

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "user@example.org"], check=True)
    (repo / "README.md").write_text("# t\n", encoding="utf-8")
    (repo / "papers").mkdir()
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
    folder = "papers/PMC9876/PMC9876545"
    blobs = {f"{folder}/{s}.yaml": (entry_dir / f"{s}.yaml").read_bytes() for s in ("paper", "experiments", "claims")}
    remote, work = tmp_path / "remote.git", tmp_path / "work"
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(repo), str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "C"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "user@example.org"], check=True)
    subprocess.run(["git", "-C", str(work), "checkout", "-qb", "pr-99"], check=True)
    for rel, raw in blobs.items():
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
    subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-qm", "PR 99"], check=True)
    head = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["git", "-C", str(work), "push", "-q", str(remote), "HEAD:refs/pull/99/head"], check=True)
    files = [{"filename": rel, "status": "added", "sha": subprocess.check_output(["git", "-C", str(work), "rev-parse", f"HEAD:{rel}"], text=True).strip()} for rel in sorted(blobs)]

    def stage(_repo_root: Path, _cls: Any, raw_blobs: dict[str, bytes]):
        docs = {n[:-5]: yaml.safe_load(raw_blobs[n].decode("utf-8")) for n in gate.ENTRY_FILES}
        return {"docs": docs, "check_paper": {"result": "passed", "completeness": check_completeness(docs, text)}}, []

    pr = {"number": 99, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head}, "user": {"login": "alice-bio", "id": 1001}, "changed_files": 3, "body": "Paper: PMC9876545\nBlocked: no\n"}
    api = FakeGitHubAPI(pr=pr, files=files)
    gout = gate.run_check(api, repo, 99, "pull_request_target", expected_sha=head, remote_url=str(remote), allow_local_remote=True, stage_runner=stage)
    assert gout is not None and gout["verdict"] == "suggest"
    gate.run_report(api, 99, gout["verdict"], head, "PMC9876545", gout["summary_b64"])
    assert api.labels == ["suggestion"]
    body = api.issue_comments[-1]["body"]
    summary = gate.decode_summary(gout["summary_b64"])
    for blob in (json.dumps(comp), json.dumps(marks), json.dumps(summary), body):
        assert canary not in blob
    line = [ln for ln in body.split("\n\n") if ln.startswith("Completeness:")]
    assert len(line) == 1
    assert re.fullmatch(
        r"Completeness: \d+ claim\(s\), \d+ main figure\(s\), \d+ main table\(s\), ~[0-9]+ words, \d+ quantitative "
        r"result sentence\(s\)(; uncovered: (figures \d+(, \d+)*)?(; )?(tables \d+(, \d+)*)?)? \(advisory: sparse entry\)\.",
        line[0],
    )


def test_severe_sparse_flag_boundaries_and_negative_controls() -> None:
    def _claims(fots: list[str]) -> dict[str, Any]:
        return {"claims": {"claims": [{"claim_id": f"c{i}", "locator": {"figure_or_table": f}} for i, f in enumerate(fots)]}}

    # Negative control (PMC12362197 shape: 4 claims, 1 figure, ~1,707 words) -> neither sparse nor severe.
    neg_txt = _make_text_with_words(n_figures=1, n_tables=0, total_words=1707, stat_sentences=4)
    neg_comp = check_completeness(_claims(["Figure 1A", "Figure 1B", "Figure 1C", "Figure 1D"]), neg_txt)
    assert neg_comp["n_figures"] == 1
    assert neg_comp["n_claims"] == 4
    assert 1650 <= neg_comp["word_count"] <= 1800
    assert neg_comp["sparse_flag"] is False
    assert neg_comp["severe_sparse_flag"] is False

    # Mild sparse (10 claims / 9 figures -> cpf = 1.11, >= 2500 words, uncovered figures) -> sparse only, not severe.
    mild_txt = _make_text_with_words(n_figures=9, n_tables=0, total_words=3500, stat_sentences=10)
    mild_comp = check_completeness(_claims(["Figure 1A"] * 10), mild_txt)
    assert mild_comp["claims_per_figure"] == 1.11
    assert mild_comp["uncovered_figures"] == [2, 3, 4, 5, 6, 7, 8, 9]
    assert mild_comp["sparse_flag"] is True
    assert mild_comp["severe_sparse_flag"] is False

    # Exact boundaries for severe_sparse_flag (all 5 conditions required):
    # 1) 2 figures (< 3), 1 claim, >= 2500 words -> False.
    t_2fig = _make_text_with_words(n_figures=2, n_tables=0, total_words=2800, stat_sentences=4)
    c_2fig = check_completeness(_claims(["Figure 1A"]), t_2fig)
    assert c_2fig["n_figures"] == 2 and c_2fig["claims_per_figure"] == 0.5
    assert c_2fig["severe_sparse_flag"] is False

    # 2) 3 figures, 3 claims (cpf == 1.00, not < 1.0), >= 2500 words, uncovered=[2, 3] -> sparse True, severe False.
    t_3fig_long = _make_text_with_words(n_figures=3, n_tables=0, total_words=2600, stat_sentences=4)
    c_cpf_eq_1 = check_completeness(_claims(["Figure 1A"] * 3), t_3fig_long)
    assert c_cpf_eq_1["claims_per_figure"] == 1.0
    assert c_cpf_eq_1["word_count"] >= 2500
    assert c_cpf_eq_1["uncovered_figures"] == [2, 3]
    assert c_cpf_eq_1["sparse_flag"] is True
    assert c_cpf_eq_1["severe_sparse_flag"] is False

    # 3) 3 figures, 2 claims (cpf == 0.67 < 1.0), < 2500 words -> sparse True, severe False.
    t_3fig_short = _make_text_with_words(n_figures=3, n_tables=0, total_words=2200, stat_sentences=4)
    c_short = check_completeness(_claims(["Figure 1A"] * 2), t_3fig_short)
    assert c_short["word_count"] < 2500
    assert c_short["claims_per_figure"] == 0.67
    assert c_short["sparse_flag"] is True
    assert c_short["severe_sparse_flag"] is False

    # 4) 3 figures, 1 claim covering Figures 1-3 (cpf == 0.33 < 1.0, >= 2500 words, uncovered == []) -> severe False.
    c_all_cov = check_completeness(_claims(["Figures 1-3"]), t_3fig_long)
    assert c_all_cov["claims_per_figure"] == 0.33
    assert c_all_cov["uncovered_figures"] == []
    assert c_all_cov["sparse_flag"] is True
    assert c_all_cov["severe_sparse_flag"] is False

    # 5) All 5 met (3 figures, 2 claims -> cpf == 0.67 < 1.0, >= 2500 words, uncovered=[2, 3]) -> severe True.
    c_sev = check_completeness(_claims(["Figure 1A"] * 2), t_3fig_long)
    assert c_sev["word_count"] >= 2500
    assert c_sev["claims_per_figure"] == 0.67
    assert c_sev["uncovered_figures"] == [2, 3]
    assert c_sev["sparse_flag"] is True
    assert c_sev["severe_sparse_flag"] is True

