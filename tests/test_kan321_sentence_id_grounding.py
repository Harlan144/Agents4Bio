"""KAN-321: tests for sentence-ID grounding (`a4b.sentence_grounding` and `a4b ground-claims`)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Callable

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from a4b import paper_text, sentence_grounding  # noqa: E402
from a4b.cli import main  # noqa: E402
from a4b.grounding import sentence_sha256  # noqa: E402
from a4b.paper_check_v02 import check_entry  # noqa: E402
from a4b.sentence_grounding import SentenceGroundingError, ground_claims, load_sentences_tsv  # noqa: E402

VALID_ENTRY = REPO_ROOT / "tests" / "fixtures" / "kan152" / "valid_entry"
BASE_PAPER_TEXT = (REPO_ROOT / "tests" / "fixtures" / "kan155" / "paper.txt").read_text(encoding="utf-8")
PMCID = "PMC91000001"


def _write_yaml(path: Path, data: Any) -> None:
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def _stage_entry(
    tmp_path: Path,
    access_status: str,
    *,
    paper_text_str: str = BASE_PAPER_TEXT,
    edit_docs: Callable[[dict[str, Any]], None] | None = None,
    cache_in_repo: bool = False,
) -> tuple[Path, Path, Path]:
    entry_dir = tmp_path / "entry"
    shutil.copytree(VALID_ENTRY, entry_dir)
    docs = {
        name: yaml.safe_load((entry_dir / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims")
    }
    for doc in docs.values():
        doc["schema_version"] = "0.4"
        doc["paper_id"] = PMCID
    licence = "CC-BY-4.0" if access_status == "open_access_reuse" else (
        "CC-BY-NC-4.0" if access_status == "free_to_read_no_reuse" else None
    )
    docs["paper"].update(access_status=access_status, license=licence, pmcid=PMCID)
    if edit_docs is not None:
        edit_docs(docs)
    for name, doc in docs.items():
        _write_yaml(entry_dir / f"{name}.yaml", doc)

    cache_dir = tmp_path / "text_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    tsv_path = paper_text.sentences_path(PMCID, cache_dir)
    if cache_in_repo:
        tsv_path.write_text(paper_text.format_sentences_tsv(paper_text_str), encoding="utf-8")
    else:
        paper_text.write_sentences_tsv(paper_text_str, tsv_path)
    return entry_dir, cache_dir, tsv_path


def _row_map(tsv_path: Path) -> dict[int, sentence_grounding.SentenceRow]:
    return load_sentences_tsv(tsv_path)


def test_open_access_resolves_sentence_ids_and_passes_check_entry(tmp_path: Path) -> None:
    def edit(docs: dict[str, Any]) -> None:
        claims = docs["claims"]["claims"]
        claims[0]["locator"]["sentence_ids"] = [3]
        claims[1]["locator"]["sentence_id"] = 4
        claims[3]["locator"]["quote"] = "[S5]"
        claims[4]["locator"]["quote"] = "[S6, S7]"
        docs["claims"]["discrepancies"] = [
            {
                "discrepancy_id": "d01",
                "kind": "within_paper",
                "statements": [
                    {"sentence_ids": [3], "locator": {"section": "Results"}},
                    {"quote": "[S4]", "locator": {"section": "Results"}},
                ],
                "claim_ids": ["K152.c01"],
            }
        ]

    entry_dir, cache_dir, tsv_path = _stage_entry(tmp_path, "open_access_reuse", edit_docs=edit)
    rows = _row_map(tsv_path)

    summary = ground_claims(entry_dir, text_cache=cache_dir)
    assert summary["access_status"] == "open_access_reuse"
    assert summary["grounded_claims"] == 4
    assert summary["grounded_discrepancy_statements"] == 2

    raw_claims_text = (entry_dir / "claims.yaml").read_text(encoding="utf-8")
    assert "sentence_ids" not in raw_claims_text
    assert "sentence_id" not in raw_claims_text
    assert str(cache_dir) not in raw_claims_text

    grounded = yaml.safe_load(raw_claims_text)
    assert grounded["claims"][0]["locator"]["quote"] == rows[3].text
    assert grounded["claims"][1]["locator"]["quote"] == rows[4].text
    assert grounded["claims"][3]["locator"]["quote"] == rows[5].text
    assert grounded["claims"][4]["locator"]["quote"] == f"{rows[6].text} {rows[7].text}"
    assert grounded["discrepancies"][0]["statements"][0]["quote"] == rows[3].text
    assert grounded["discrepancies"][0]["statements"][1]["quote"] == rows[4].text

    paper_txt = tmp_path / "paper.txt"
    paper_txt.write_text(BASE_PAPER_TEXT, encoding="utf-8")
    res = check_entry(entry_dir, paper_txt, fetch=False)
    assert res["result"] == "passed", res["errors"]


def test_open_access_strips_cf_characters_and_checks_explicit_quote_match(tmp_path: Path) -> None:
    def edit(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][0]["locator"]["sentence_ids"] = [1]
        docs["claims"]["claims"][1]["locator"]["sentence_ids"] = [2]
        docs["claims"]["claims"][1]["locator"]["quote"] = "FAKE_GENE_1 and FAKE_GENE_2 levels rose together."
        docs["claims"]["claims"][3]["locator"]["sentence_id"] = 3
        docs["claims"]["claims"][4]["locator"]["quote"] = "[S4]"

    entry_dir, cache_dir, tsv_path = _stage_entry(tmp_path, "open_access_reuse", edit_docs=edit)
    # Inject Unicode Cf characters into TSV rows (U+200B, U+200D, U+2060, U+FEFF, U+00AD).
    sent1 = "FAKE_GENE_1\u200b RNA was\u200d higher\u2060 in fixture\ufeff donors\u00ad today."
    sent2 = "FAKE_GENE_1 and FAKE_GENE_2\u200c levels rose together."
    sent3 = "Fixture sign A marked fixture disease A in every cohort."
    sent4 = "Higher FAKE_GENE_3 predicted fixture outcome B."
    tsv_lines = [paper_text.SENTENCES_TSV_HEADER]
    for idx, sent in enumerate((sent1, sent2, sent3, sent4), start=1):
        tsv_lines.append(f"{idx}\t{' '.join(sent.split()[:5])}\t{sentence_sha256(sent)}\t{sent}")
    tsv_path.write_text("\n".join(tsv_lines) + "\n", encoding="utf-8")

    summary = ground_claims(entry_dir, sentences_file=tsv_path)
    assert summary["grounded_claims"] == 4
    grounded = yaml.safe_load((entry_dir / "claims.yaml").read_text(encoding="utf-8"))
    assert grounded["claims"][0]["locator"]["quote"] == "FAKE_GENE_1 RNA was higher in fixture donors today."
    assert grounded["claims"][1]["locator"]["quote"] == "FAKE_GENE_1 and FAKE_GENE_2 levels rose together."
    for ch in ("\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", "\u00ad"):
        assert ch not in (entry_dir / "claims.yaml").read_text(encoding="utf-8")


def test_open_access_refuses_quote_over_2000_chars(tmp_path: Path) -> None:
    exact_2000 = "x" * 2000
    over_2000 = "y" * 2001

    def edit_ok(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][0]["locator"]["sentence_ids"] = [1]

    entry_dir, cache_dir, tsv_path = _stage_entry(tmp_path, "open_access_reuse", edit_docs=edit_ok)
    tsv_path.write_text(
        "\n".join(
            [
                paper_text.SENTENCES_TSV_HEADER,
                f"1\t{exact_2000[:10]}\t{sentence_sha256(exact_2000)}\t{exact_2000}",
                f"2\t{over_2000[:10]}\t{sentence_sha256(over_2000)}\t{over_2000}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    summary = ground_claims(entry_dir, text_cache=cache_dir)
    assert summary["grounded_claims"] == 1
    assert len(yaml.safe_load((entry_dir / "claims.yaml").read_text(encoding="utf-8"))["claims"][0]["locator"]["quote"]) == 2000

    # Now exceed 2000 chars via a single long sentence and via joining two sentences.
    for bad_ids in ([2], [1, 2]):
        claims_doc = yaml.safe_load((entry_dir / "claims.yaml").read_text(encoding="utf-8"))
        claims_doc["claims"][0]["locator"].pop("quote", None)
        claims_doc["claims"][0]["locator"]["sentence_ids"] = bad_ids
        _write_yaml(entry_dir / "claims.yaml", claims_doc)
        before_raw = (entry_dir / "claims.yaml").read_text(encoding="utf-8")
        with pytest.raises(SentenceGroundingError, match="exceeds 2000 characters"):
            ground_claims(entry_dir, text_cache=cache_dir)
        assert (entry_dir / "claims.yaml").read_text(encoding="utf-8") == before_raw


@pytest.mark.parametrize("access_status", ["free_to_read_no_reuse", "closed_access"])
def test_non_reuse_expands_sha256_validates_short_anchor_and_passes_check(
    tmp_path: Path, access_status: str
) -> None:
    def edit(docs: dict[str, Any]) -> None:
        claims = docs["claims"]["claims"]
        claims[0]["locator"].update(sentence_ids=[3], short_anchor="FAKE_GENE_1 RNA was higher in")
        claims[1]["locator"].update(sentence_id=4, short_anchor="FAKE_GENE_1 and FAKE_GENE_2 levels rose")
        claims[3]["locator"].update(quote="[S5]", short_anchor="Fixture sign A marked fixture")
        claims[4]["locator"].update(sentence_ids=[6], short_anchor="Higher FAKE_GENE_3 predicted fixture outcome")
        docs["claims"]["discrepancies"] = [
            {
                "discrepancy_id": "d01",
                "kind": "within_paper",
                "statements": [
                    {
                        "sentence_ids": [7],
                        "short_anchor": "Fixture cells serve as a",
                        "locator": {"section": "Results"},
                    },
                    {
                        "quote": "Figure 1 panel B shows lower signal.",
                        "locator": {"section": "Results", "figure_or_table": "Figure 1"},
                        "read_from_figure": True,
                    },
                ],
                "claim_ids": ["K152.c01"],
            }
        ]

    entry_dir, cache_dir, tsv_path = _stage_entry(tmp_path, access_status, edit_docs=edit)
    rows = _row_map(tsv_path)

    summary = ground_claims(entry_dir, text_cache=cache_dir)
    assert summary["access_status"] == access_status
    assert summary["grounded_claims"] == 4
    assert summary["grounded_discrepancy_statements"] == 1

    raw_claims_text = (entry_dir / "claims.yaml").read_text(encoding="utf-8")
    assert "sentence_ids" not in raw_claims_text
    assert "sentence_id" not in raw_claims_text
    # Zero verbatim paper sentences stored anywhere in claims.yaml.
    for idx in (3, 4, 5, 6, 7):
        assert rows[idx].text not in raw_claims_text

    grounded = yaml.safe_load(raw_claims_text)
    assert grounded["claims"][0]["locator"]["sentence_sha256"] == rows[3].sentence_sha256
    assert grounded["claims"][0]["locator"]["short_anchor"] == "FAKE_GENE_1 RNA was higher in"
    assert "quote" not in grounded["claims"][0]["locator"]
    assert "quote" not in grounded["claims"][3]["locator"]
    assert grounded["claims"][3]["locator"]["sentence_sha256"] == rows[5].sentence_sha256
    assert grounded["discrepancies"][0]["statements"][0]["sentence_sha256"] == rows[7].sentence_sha256

    paper_txt = tmp_path / "paper.txt"
    paper_txt.write_text(BASE_PAPER_TEXT, encoding="utf-8")
    res = check_entry(entry_dir, paper_txt, fetch=False)
    assert res["result"] == "passed", res["errors"]

    # An explicit 8-word short_anchor (max allowed) is also accepted on dry-run.
    claims_doc = yaml.safe_load((entry_dir / "claims.yaml").read_text(encoding="utf-8"))
    claims_doc["claims"][0]["locator"].pop("sentence_sha256", None)
    claims_doc["claims"][0]["locator"]["sentence_ids"] = [3]
    claims_doc["claims"][0]["locator"]["short_anchor"] = "FAKE_GENE_1 RNA was higher in fixture disease A"
    _write_yaml(entry_dir / "claims.yaml", claims_doc)
    eight_word_summary = ground_claims(entry_dir, text_cache=cache_dir, dry_run=True)
    assert eight_word_summary["grounded_claims"] == 1


@pytest.mark.parametrize("access_status", ["free_to_read_no_reuse", "closed_access"])
def test_non_reuse_refuses_missing_invalid_or_overlong_short_anchor_and_never_invents(
    tmp_path: Path, access_status: str
) -> None:
    def edit_missing(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][0]["locator"]["sentence_ids"] = [3]

    entry_dir, cache_dir, _ = _stage_entry(tmp_path, access_status, edit_docs=edit_missing)

    # 1) Missing short_anchor -> fail loudly (never silently invent from TSV)
    with pytest.raises(SentenceGroundingError, match="short_anchor"):
        ground_claims(entry_dir, text_cache=cache_dir)

    # 2) > 8 words short_anchor -> fail loudly
    claims_doc = yaml.safe_load((entry_dir / "claims.yaml").read_text(encoding="utf-8"))
    claims_doc["claims"][0]["locator"]["short_anchor"] = "FAKE_GENE_1 RNA was higher in fixture disease A donors"
    _write_yaml(entry_dir / "claims.yaml", claims_doc)
    with pytest.raises(SentenceGroundingError, match="exceeds 8 words"):
        ground_claims(entry_dir, text_cache=cache_dir)

    # 3) short_anchor not present in the referenced sentence -> fail loudly without leaking sentence text
    claims_doc["claims"][0]["locator"]["short_anchor"] = "Unrelated words not in sentence"
    _write_yaml(entry_dir / "claims.yaml", claims_doc)
    with pytest.raises(SentenceGroundingError, match="does not match sentence ID 3") as exc_info:
        ground_claims(entry_dir, text_cache=cache_dir)
    assert "FAKE_GENE_1 RNA was higher" not in str(exc_info.value)

    # 4) Multiple sentence IDs on non-reuse -> fail loudly
    claims_doc["claims"][0]["locator"]["sentence_ids"] = [3, 4]
    claims_doc["claims"][0]["locator"]["short_anchor"] = "FAKE_GENE_1 RNA was higher"
    _write_yaml(entry_dir / "claims.yaml", claims_doc)
    with pytest.raises(SentenceGroundingError, match="requires exactly 1 sentence ID"):
        ground_claims(entry_dir, text_cache=cache_dir)

    # 5) Explicit verbatim quote on non-reuse -> fail loudly
    claims_doc["claims"][0]["locator"]["sentence_ids"] = [3]
    claims_doc["claims"][0]["locator"]["quote"] = "Some explicit verbatim paper text."
    _write_yaml(entry_dir / "claims.yaml", claims_doc)
    with pytest.raises(SentenceGroundingError, match="does not permit verbatim quote"):
        ground_claims(entry_dir, text_cache=cache_dir)

    # 6) short_anchor containing disallowed Cf character -> fail loudly
    claims_doc["claims"][0]["locator"].pop("quote", None)
    claims_doc["claims"][0]["locator"]["short_anchor"] = "FAKE_GENE_1\u200b RNA was higher"
    _write_yaml(entry_dir / "claims.yaml", claims_doc)
    with pytest.raises(SentenceGroundingError, match="disallowed character"):
        ground_claims(entry_dir, text_cache=cache_dir)

    # 7) Two records sharing same sentence ID with mismatched short_anchor -> fail loudly
    claims_doc["claims"][0]["locator"]["short_anchor"] = "FAKE_GENE_1 RNA was higher"
    claims_doc["claims"][1]["locator"].update(sentence_ids=[3], short_anchor="in fixture healthy donors")
    _write_yaml(entry_dir / "claims.yaml", claims_doc)
    with pytest.raises(SentenceGroundingError, match="must use the same short_anchor"):
        ground_claims(entry_dir, text_cache=cache_dir)


def test_refuses_out_of_range_empty_duplicate_and_conflicting_inputs(tmp_path: Path) -> None:
    entry_dir, cache_dir, _ = _stage_entry(tmp_path, "open_access_reuse")
    base_claims = yaml.safe_load((entry_dir / "claims.yaml").read_text(encoding="utf-8"))

    bad_cases: list[tuple[dict[str, Any], str]] = [
        ({"sentence_ids": []}, "non-empty list"),
        ({"sentence_ids": [0]}, "out-of-range"),
        ({"sentence_ids": [-2]}, "out-of-range"),
        ({"sentence_ids": [999]}, "out of range"),
        ({"quote": "[S0]"}, "out-of-range"),
        ({"quote": "[S999]"}, "out of range"),
        ({"sentence_ids": [True]}, "boolean"),
        ({"sentence_ids": [1.5]}, "invalid sentence ID"),
        ({"sentence_ids": ["not_an_id"]}, "invalid sentence ID"),
        ({"sentence_ids": [3, 3]}, "duplicate sentence ID"),
        ({"sentence_id": 3, "sentence_ids": [3]}, "not both"),
        ({"sentence_ids": [3], "quote": "Different text entirely."}, "conflicts with sentence_ids"),
        ({"sentence_ids": [3], "quote": "[S4]"}, "conflict with bracket reference"),
    ]
    for patch, expected_msg in bad_cases:
        doc = yaml.safe_load(yaml.safe_dump(base_claims))
        doc["claims"][0]["locator"].update(patch)
        _write_yaml(entry_dir / "claims.yaml", doc)
        with pytest.raises(SentenceGroundingError, match=expected_msg):
            ground_claims(entry_dir, text_cache=cache_dir)

    # Stray sentence_ids outside locator or on repository statement fails loudly.
    doc = yaml.safe_load(yaml.safe_dump(base_claims))
    doc["claims"][0]["sentence_ids"] = [3]
    _write_yaml(entry_dir / "claims.yaml", doc)
    with pytest.raises(SentenceGroundingError, match="unexpected draft sentence-ID key"):
        ground_claims(entry_dir, text_cache=cache_dir)

    doc = yaml.safe_load(yaml.safe_dump(base_claims))
    doc["claims"][0]["locator"]["quote"] = "[Supplementary Fig. 1]"
    _write_yaml(entry_dir / "claims.yaml", doc)
    summary = ground_claims(entry_dir, text_cache=cache_dir)
    assert summary["grounded_claims"] == 0
    assert yaml.safe_load((entry_dir / "claims.yaml").read_text(encoding="utf-8"))["claims"][0]["locator"]["quote"] == "[Supplementary Fig. 1]"


def test_refuses_malformed_sentences_tsv(tmp_path: Path) -> None:
    entry_dir, _, tsv_path = _stage_entry(tmp_path, "open_access_reuse", edit_docs=lambda d: d["claims"]["claims"][0]["locator"].update(sentence_ids=[1]))
    valid_sha = sentence_sha256("Valid sentence text.")

    malformed_cases = [
        ("", "empty"),
        ("wrong\theader\tcol\ttext\n1\ta\t" + valid_sha + "\tValid sentence text.\n", "expected header"),
        (paper_text.SENTENCES_TSV_HEADER + "\n", "no sentence rows"),
        (paper_text.SENTENCES_TSV_HEADER + "\n1\tonly_three_cols\t" + valid_sha + "\n", "tab-separated columns"),
        (paper_text.SENTENCES_TSV_HEADER + "\nabc\tanchor\t" + valid_sha + "\tText.\n", "invalid sentence_index"),
        (paper_text.SENTENCES_TSV_HEADER + "\n0\tanchor\t" + valid_sha + "\tText.\n", "must be >= 1"),
        (
            paper_text.SENTENCES_TSV_HEADER
            + f"\n1\tanchor\t{valid_sha}\tFirst.\n1\tanchor\t{valid_sha}\tDuplicate.\n",
            "duplicate sentence_index",
        ),
        (paper_text.SENTENCES_TSV_HEADER + "\n1\tanchor\tnot-a-sha\tText.\n", "invalid sentence_sha256"),
        (paper_text.SENTENCES_TSV_HEADER + f"\n1\tanchor\t{valid_sha}\t   \n", "empty sentence text"),
        (paper_text.SENTENCES_TSV_HEADER + f"\n1\tanchor\t{valid_sha}\tText.\n\n", "blank line"),
    ]
    for bad_content, expected_msg in malformed_cases:
        tsv_path.write_text(bad_content, encoding="utf-8")
        with pytest.raises(SentenceGroundingError, match=expected_msg):
            ground_claims(entry_dir, sentences_file=tsv_path)


def test_refuses_symlink_fifo_oversized_and_git_repo_sentences_tsv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry_dir, cache_dir, tsv_path = _stage_entry(
        tmp_path,
        "open_access_reuse",
        edit_docs=lambda d: d["claims"]["claims"][0]["locator"].update(sentence_ids=[3]),
    )

    # 1) Symlink .sentences.tsv refused (plus O_NONBLOCK / read_regular_file guard)
    real_tsv = tmp_path / "real.sentences.tsv"
    real_tsv.write_text(tsv_path.read_text(encoding="utf-8"), encoding="utf-8")
    tsv_path.unlink()
    tsv_path.symlink_to(real_tsv)
    with pytest.raises(SentenceGroundingError, match="symbolic link"):
        ground_claims(entry_dir, text_cache=cache_dir)
    tsv_path.unlink()
    real_tsv.rename(tsv_path)

    # 2) Directory / non-regular FIFO refused (O_NONBLOCK prevents hang on FIFO)
    fifo_path = tmp_path / "fifo.sentences.tsv"
    if hasattr(os, "mkfifo"):
        os.mkfifo(fifo_path)
        with pytest.raises(SentenceGroundingError, match="not a regular file"):
            ground_claims(entry_dir, sentences_file=fifo_path)

    # 3) Oversized TSV refused via MAX_SENTENCES_TSV_BYTES cap
    monkeypatch.setattr(sentence_grounding, "MAX_SENTENCES_TSV_BYTES", 32)
    with pytest.raises(SentenceGroundingError, match="exceeds maximum size"):
        ground_claims(entry_dir, text_cache=cache_dir)
    monkeypatch.undo()

    # 4) Verify read_regular_file is called when loading sentences TSV
    calls: list[Path] = []
    orig_read = sentence_grounding.read_regular_file

    def tracked_read(path: str | Path, **kwargs: Any) -> bytes:
        calls.append(Path(path))
        return orig_read(path, **kwargs)

    monkeypatch.setattr(sentence_grounding, "read_regular_file", tracked_read)
    ground_claims(entry_dir, sentences_file=tsv_path, dry_run=True)
    assert tsv_path in calls
    monkeypatch.undo()

    # 5) .sentences.tsv inside a git working tree refused (directly and via symlinked cache)
    git_repo = tmp_path / "git_repo"
    git_repo.mkdir()
    (git_repo / ".git").mkdir()
    in_repo_cache = git_repo / "cache"
    in_repo_cache.mkdir()
    in_repo_tsv = in_repo_cache / f"{PMCID}.sentences.tsv"
    in_repo_tsv.write_text(tsv_path.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(SentenceGroundingError, match="inside a git working tree"):
        ground_claims(entry_dir, text_cache=in_repo_cache)
    with pytest.raises(SentenceGroundingError, match="inside a git working tree"):
        ground_claims(entry_dir, sentences_file=in_repo_tsv)

    sym_dir = tmp_path / "sym_cache_link"
    sym_dir.symlink_to(in_repo_cache)
    with pytest.raises(SentenceGroundingError, match="inside a git working tree"):
        ground_claims(entry_dir, text_cache=sym_dir)


def test_cli_ground_claims_json_dry_run_out_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    entry_dir, cache_dir, tsv_path = _stage_entry(
        tmp_path,
        "open_access_reuse",
        edit_docs=lambda d: d["claims"]["claims"][0]["locator"].update(sentence_ids=[3]),
    )
    rows = _row_map(tsv_path)
    out_claims = tmp_path / "grounded_claims.yaml"

    # Dry-run with A4B_TEXT_CACHE env var leaves claims.yaml unchanged
    monkeypatch.setenv(paper_text.CACHE_ENV, str(cache_dir))
    before_raw = (entry_dir / "claims.yaml").read_text(encoding="utf-8")
    assert main(["ground-claims", str(entry_dir), "--dry-run", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["grounded_claims"] == 1
    assert (entry_dir / "claims.yaml").read_text(encoding="utf-8") == before_raw

    # Explicit --out writes clean grounded YAML
    assert main(["ground-claims", str(entry_dir), "--out", str(out_claims)]) == 0
    out_text = capsys.readouterr().out
    assert "grounded 1 claim(s)" in out_text
    assert yaml.safe_load(out_claims.read_text(encoding="utf-8"))["claims"][0]["locator"]["quote"] == rows[3].text

    # Subprocess CLI execution with --sentences
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "a4b.cli",
            "ground-claims",
            str(entry_dir),
            "--sentences",
            str(tsv_path),
            "--json",
        ],
        capture_output=True,
        text=True,
        env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(SRC_DIR)},
        cwd=str(REPO_ROOT),
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    sub_payload = json.loads(proc.stdout)
    assert sub_payload["grounded_claims"] == 1

    # Failure exits 1 with clear stderr message
    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)
    assert main(["ground-claims", str(entry_dir)]) == 1
    assert "ground-claims failed:" in capsys.readouterr().err


def test_refuses_duplicate_yaml_keys_in_paper_and_claims(tmp_path: Path) -> None:
    entry_dir, cache_dir, _ = _stage_entry(
        tmp_path,
        "free_to_read_no_reuse",
        edit_docs=lambda d: d["claims"]["claims"][0]["locator"].update(
            sentence_ids=[3], short_anchor="FAKE_GENE_1 RNA was higher in"
        ),
    )
    paper_raw = (entry_dir / "paper.yaml").read_text(encoding="utf-8")
    claims_raw = (entry_dir / "claims.yaml").read_text(encoding="utf-8")

    # Duplicate access_status in paper.yaml must fail loudly instead of last-wins.
    dup_paper = paper_raw.replace(
        "access_status: free_to_read_no_reuse",
        "access_status: free_to_read_no_reuse\naccess_status: open_access_reuse",
        1,
    )
    (entry_dir / "paper.yaml").write_text(dup_paper, encoding="utf-8")
    with pytest.raises(SentenceGroundingError, match="duplicate"):
        ground_claims(entry_dir, text_cache=cache_dir)
    assert (entry_dir / "claims.yaml").read_text(encoding="utf-8") == claims_raw

    # Restore paper.yaml and test duplicate nested key in claims.yaml.
    (entry_dir / "paper.yaml").write_text(paper_raw, encoding="utf-8")
    dup_claims = claims_raw.replace(
        "short_anchor: FAKE_GENE_1 RNA was higher in",
        "short_anchor: Bad ignored anchor\n    short_anchor: FAKE_GENE_1 RNA was higher in",
        1,
    )
    (entry_dir / "claims.yaml").write_text(dup_claims, encoding="utf-8")
    with pytest.raises(SentenceGroundingError, match="duplicate"):
        ground_claims(entry_dir, text_cache=cache_dir)
    assert (entry_dir / "claims.yaml").read_text(encoding="utf-8") == dup_claims

    # Duplicate top-level key in claims.yaml also refused.
    (entry_dir / "claims.yaml").write_text(
        claims_raw + "\npaper_id: PMC99999999\n",
        encoding="utf-8",
    )
    with pytest.raises(SentenceGroundingError, match="duplicate"):
        ground_claims(entry_dir, text_cache=cache_dir)


def test_open_access_refuses_non_contiguous_and_accepts_contiguous_across_paragraphs(tmp_path: Path) -> None:
    paragraph_text = (
        "Alpha sentinel expression doubled rapidly in treated donor organoids.\n\n"
        "Beta control marker remained unchanged across baseline replicates.\n"
        "Gamma pathway activation correlated strongly with phenotype severity.\n"
        "Delta recovery signal normalized fully after drug washout.\n"
    )
    entry_dir, cache_dir, _ = _stage_entry(tmp_path, "open_access_reuse", paper_text_str=paragraph_text)
    base_claims = yaml.safe_load((entry_dir / "claims.yaml").read_text(encoding="utf-8"))

    # Non-contiguous or out-of-order multi-sentence spans must fail loudly and leave claims.yaml untouched.
    for bad_patch in (
        {"quote": "[S1, S3]"},
        {"sentence_ids": [1, 3]},
        {"sentence_ids": [2, 1]},
        {"quote": "[S2, S1]"},
        {"sentence_ids": [1, 2, 4]},
    ):
        doc = yaml.safe_load(yaml.safe_dump(base_claims))
        doc["claims"][0]["locator"].update(bad_patch)
        _write_yaml(entry_dir / "claims.yaml", doc)
        before_raw = (entry_dir / "claims.yaml").read_text(encoding="utf-8")
        with pytest.raises(SentenceGroundingError, match="contiguous and ascending"):
            ground_claims(entry_dir, text_cache=cache_dir)
        assert (entry_dir / "claims.yaml").read_text(encoding="utf-8") == before_raw

    # Non-reuse also refuses [1, 3] loudly.
    nonreuse_dir, nonreuse_cache, _ = _stage_entry(tmp_path / "nonreuse", "free_to_read_no_reuse", paper_text_str=paragraph_text)
    nr_doc = yaml.safe_load((nonreuse_dir / "claims.yaml").read_text(encoding="utf-8"))
    nr_doc["claims"][0]["locator"].update(sentence_ids=[1, 3], short_anchor="Alpha sentinel expression")
    _write_yaml(nonreuse_dir / "claims.yaml", nr_doc)
    with pytest.raises(SentenceGroundingError, match="requires exactly 1 sentence ID"):
        ground_claims(nonreuse_dir, text_cache=nonreuse_cache)

    # Contiguous [S1, S2] across a paragraph boundary and [S1, S2, S3] pass check_entry round-trip.
    ok_doc = yaml.safe_load(yaml.safe_dump(base_claims))
    ok_doc["claims"][0]["locator"]["quote"] = "[S1, S2]"
    ok_doc["claims"][1]["locator"]["sentence_ids"] = [1, 2, 3]
    ok_doc["claims"][3]["locator"]["quote"] = "[S3]"
    ok_doc["claims"][4]["locator"]["quote"] = "[S4]"
    _write_yaml(entry_dir / "claims.yaml", ok_doc)

    summary = ground_claims(entry_dir, text_cache=cache_dir)
    assert summary["grounded_claims"] == 4

    paper_txt = tmp_path / "paper.txt"
    paper_txt.write_text(paragraph_text, encoding="utf-8")
    res = check_entry(entry_dir, paper_txt, fetch=False)
    assert res["result"] == "passed", res["errors"]
