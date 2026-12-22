"""KAN-268: non-reuse free-text fields cannot hold whole paper sentences or homoglyph-obfuscated text."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import shutil
import sys
import time
from typing import Any, Callable
import unicodedata

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from a4b import paper_text  # noqa: E402
from a4b._confusables import EXCLUDED_SCIENTIFIC_GREEK  # noqa: E402
from a4b.kan116_exclusions import check_stored_paper_exclusions, load_kan116_legacy_exclusions  # noqa: E402
from conftest import REAL_CORPUS_PINNED_PAPERS, select_corpus_sample  # noqa: E402
from a4b.grounding import (  # noqa: E402
    MAX_ANCHOR_WORDS,
    PaperLabelSkeletonIndex,
    _sentence_tokens,
    _skeleton_with_bounds,
    _strip_outer_bracket_tags,
    _tokens,
    fold_lookalikes,
    normalize_text,
    paper_sentence_index,
    reproduces_paper_sentence,
    sentence_locator,
    sentence_sha256,
    word_runs,
)
from a4b.paper_check_v02 import _copied_text_problems, check_entry  # noqa: E402

VALID = REPO_ROOT / "tests" / "fixtures" / "kan152" / "valid_entry"
BASE_PAPER_TEXT = (REPO_ROOT / "tests" / "fixtures" / "kan155" / "paper.txt").read_text(encoding="utf-8")
PMCID = "PMC0000001"
SENTENCES = {
    "K152.c01": "FAKE_GENE_1 RNA was higher in fixture disease A donors than in fixture healthy donors.",
    "K152.c02": "FAKE_GENE_1 and FAKE_GENE_2 levels rose together across fixture donors.",
    "K152.c04": "Fixture sign A marked fixture disease A in every cohort.",
    "K152.c05": "Higher FAKE_GENE_3 predicted fixture outcome B.",
}
SHORT_THREE = "FAKE_GENE_9 rose sharply."
SHORT_SIX = "FAKE_GENE_7 levels fell after fixture treatment."
SHORT_SIX_Y = "Healthy mice stayed calm during therapy."
SHORT_FIVE = "FAKE_GENE_8 rose in fixture cases."
SHORT_FOUR = "FAKE_GENE_4 levels stayed flat."
SHORT_APOS_HYPHEN = "FAKE_GENE_14's half-life doubled in fixture cells."
SHORT_DECIMAL = "FAKE_GENE_7 rose 1.5 fold today."
SHORT_PARENS = "FAKE_GENE_4 (WT) stayed flat today."
SHORT_EIGHT = "FAKE_GENE_8 levels fell markedly after fixture drug treatment."
LONG_TEN = "FAKE_GENE_10 levels rose sharply after prolonged daily fixture drug exposure."
LONG_RATIO = "Fixture lysates were probed with anti-FAKE_GENE_17 antibody at 1:1000 dilution overnight."
LONG_GLUED_BRACKET = "Sorted fixture cells from donors expressed FAKE_GENE_18(high) levels after stimulation."
UNANCHORED_LONG = (
    "Patients in cohort Z showed elevated FAKE_GENE_12 expression compared with healthy baseline controls."
)
SPLIT_SIXTEEN = (
    "Patients in cohort Z showed elevated FAKE_GENE_12 expression compared with healthy baseline controls across all centers."
)
BIO_SYMBOL_SENTENCE = "TNF-\u03b1 levels rose 2 \u00b1 1 fold in fixture \u03b1 cells."
HYPHEN_SAFE_SENTENCE = "TNF-alpha and IL-1beta rose in fixture donors across matched cohorts."
HYPHEN_FOUR = "TNF-alpha levels stayed flat."
HYPHEN_NINE = "Patients showed elevated TNF-alpha levels in all fixture cases."
STRUCTURAL_HEADING = "FAKE_GENE_20 loss slows fixture wound closure"
STRUCTURAL_FILE = "Fixture source data table for Figure 1"
PAPER_TEXT = (
    BASE_PAPER_TEXT
    + f"\n{SHORT_THREE}\n{SHORT_SIX}\n{SHORT_SIX_Y}\n{SHORT_FIVE}\n{SHORT_FOUR}\n{SHORT_APOS_HYPHEN}\n"
    + f"{SHORT_DECIMAL}\n{SHORT_PARENS}\n{SHORT_EIGHT}\n{LONG_TEN}\n{LONG_RATIO}\n{LONG_GLUED_BRACKET}\n"
    + f"{UNANCHORED_LONG}\n{SPLIT_SIXTEEN}\n{BIO_SYMBOL_SENTENCE}\n{HYPHEN_SAFE_SENTENCE}\n"
    + f"{HYPHEN_FOUR}\n{HYPHEN_NINE}\n"
    + f"\n## {STRUCTURAL_HEADING}\nFixture wounds were imaged daily.\n\n"
    + f"[Figure 1]\n{STRUCTURAL_HEADING}. (A) Fixture wound area over seven days.\n\n"
    + f"{STRUCTURAL_FILE}\n"
    + "[Extended Data Figure 1]\nCaption summary text.\n"
)


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(url: str) -> bytes:
        raise AssertionError(f"a test made a network request: {url}")

    monkeypatch.setattr(paper_text, "_http_get", refuse)
    monkeypatch.setattr(paper_text, "PAUSE_SECONDS", 0)
    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)


def _make_entry(tmp_path: Path, access_status: str, edit: Callable[[dict[str, Any]], None] | None = None) -> Path:
    folder = tmp_path / "entry"
    shutil.copytree(VALID, folder)
    docs = {
        name: yaml.safe_load((folder / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims")
    }
    for doc in docs.values():
        doc["schema_version"] = "0.4"
        doc["paper_id"] = PMCID
    licence = "CC-BY-4.0" if access_status == "open_access_reuse" else "CC-BY-NC-4.0"
    docs["paper"].update(access_status=access_status, license=licence, pmcid=PMCID)
    for claim in docs["claims"]["claims"]:
        cid = claim["claim_id"]
        if cid in SENTENCES:
            if access_status == "open_access_reuse":
                claim["locator"]["quote"] = SENTENCES[cid]
            else:
                located = sentence_locator(SENTENCES[cid], PAPER_TEXT)
                assert located is not None
                claim["locator"].update(located)
    if edit:
        edit(docs)
    for name, doc in docs.items():
        (folder / f"{name}.yaml").write_text(
            yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8"
        )
    return folder


def _add_discrepancy(
    docs: dict[str, Any], st0: dict[str, Any], st1: dict[str, Any], kind: str = "within_paper"
) -> None:
    docs["claims"]["discrepancies"] = [{
        "discrepancy_id": "d01",
        "kind": kind,
        "statements": [st0, st1],
        "claim_ids": ["K152.c01"],
    }]


def _paper_statement() -> dict[str, Any]:
    loc = sentence_locator(SENTENCES["K152.c04"], PAPER_TEXT)
    assert loc is not None
    return {**loc, "locator": {"section": "Results"}}


def _fig_statement(quote: str, *, figure_or_table: str = "Figure 2") -> dict[str, Any]:
    return {
        "quote": quote,
        "locator": {"section": "Results", "figure_or_table": figure_or_table},
        "read_from_figure": True,
    }


def _repo_statement(quote: str) -> dict[str, Any]:
    return {"quote": quote, "repository": "GEO", "accession": "GSE000000", "field": "diagnosis"}


def _cyrillic_obfuscate(sentence: str) -> str:
    """Replace Latin letters with Cyrillic lookalikes in every fourth word to break 5-word ASCII runs."""
    table = str.maketrans({"e": "\u0435", "a": "\u0430", "o": "\u043e", "c": "\u0441", "p": "\u0440", "i": "\u0456"})
    words = sentence.split()
    return " ".join(w.translate(table) if idx % 4 == 2 else w for idx, w in enumerate(words))


def _greek_obfuscate(sentence: str) -> str:
    """Replace Latin letters with Greek lookalikes across words."""
    table = str.maketrans({"o": "\u03bf", "i": "\u03b9", "p": "\u03c1", "A": "\u0391", "E": "\u0395", "O": "\u039f"})
    words = sentence.split()
    return " ".join(w.translate(table) if idx % 3 == 1 else w for idx, w in enumerate(words))


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
@pytest.mark.parametrize("sentence", [SHORT_SIX, SHORT_FIVE, SHORT_FOUR])
def test_nonreuse_refuses_short_whole_sentence_in_read_from_figure(
    tmp_path: Path, status: str, sentence: str
) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")

    def edit(docs: dict[str, Any]) -> None:
        _add_discrepancy(docs, _paper_statement(), _fig_statement(sentence))

    out = check_entry(_make_entry(tmp_path, status, edit), text_file)
    assert out["result"] == "refused"
    assert [e["kind"] for e in out["errors"]] == ["QUOTE"]
    assert "discrepancies[0].statements[1].quote" in out["errors"][0]["message"]
    assert "reproduce a whole sentence" in out["errors"][0]["message"]


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
@pytest.mark.parametrize("sentence", [SHORT_SIX, SHORT_FIVE, SHORT_FOUR])
def test_nonreuse_refuses_short_whole_sentence_in_repository_statement(
    tmp_path: Path, status: str, sentence: str
) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")

    def edit(docs: dict[str, Any]) -> None:
        _add_discrepancy(docs, _paper_statement(), _repo_statement(sentence), kind="paper_vs_repository")

    out = check_entry(_make_entry(tmp_path, status, edit), text_file)
    assert out["result"] == "refused"
    assert [e["kind"] for e in out["errors"]] == ["QUOTE"]
    assert "discrepancies[0].statements[1].quote" in out["errors"][0]["message"]
    assert "reproduce a whole sentence" in out["errors"][0]["message"]


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
def test_nonreuse_refuses_whole_sentence_in_notes_and_embedded_clauses(tmp_path: Path, status: str) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")

    # Standalone 6-word sentence in notes
    def note_exact(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][0]["notes"] = SHORT_SIX[:-1]

    out_exact = check_entry(_make_entry(tmp_path / "exact", status, note_exact), text_file)
    assert out_exact["result"] == "refused" and out_exact["errors"][0]["kind"] == "QUOTE"
    assert "claims[0].notes" in out_exact["errors"][0]["message"]

    # Prefixed with colon in read_from_figure
    def fig_prefixed(docs: dict[str, Any]) -> None:
        _add_discrepancy(docs, _paper_statement(), _fig_statement(f"From panel B: {SHORT_FOUR}"))

    out_prefix = check_entry(_make_entry(tmp_path / "prefix", status, fig_prefixed), text_file)
    assert out_prefix["result"] == "refused" and out_prefix["errors"][0]["kind"] == "QUOTE"

    # Embedded >=6-word sentence without punctuation in repository quote
    def repo_embedded(docs: dict[str, Any]) -> None:
        _add_discrepancy(
            docs,
            _paper_statement(),
            _repo_statement(f"Record summary reports {SHORT_SIX[:-1]} across samples"),
            kind="paper_vs_repository",
        )

    out_embed = check_entry(_make_entry(tmp_path / "embed", status, repo_embedded), text_file)
    assert out_embed["result"] == "refused" and out_embed["errors"][0]["kind"] == "QUOTE"


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
@pytest.mark.parametrize("obfuscate", [_cyrillic_obfuscate, _greek_obfuscate])
def test_nonreuse_refuses_homoglyph_obfuscated_long_and_short_sentences(
    tmp_path: Path, status: str, obfuscate: Callable[[str], str]
) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")

    long_obf = obfuscate(UNANCHORED_LONG)
    short_obf = obfuscate(SHORT_SIX)
    assert long_obf != UNANCHORED_LONG and short_obf != SHORT_SIX

    # Long passage obfuscated in read_from_figure (9+ word check catches it once homoglyphs fold)
    def fig_long(docs: dict[str, Any]) -> None:
        _add_discrepancy(docs, _paper_statement(), _fig_statement(long_obf))

    out_fig = check_entry(_make_entry(tmp_path / "fig_long", status, fig_long), text_file)
    assert out_fig["result"] == "refused" and [e["kind"] for e in out_fig["errors"]] == ["QUOTE"]

    # Long passage obfuscated in repository quote
    def repo_long(docs: dict[str, Any]) -> None:
        _add_discrepancy(docs, _paper_statement(), _repo_statement(long_obf), kind="paper_vs_repository")

    out_repo = check_entry(_make_entry(tmp_path / "repo_long", status, repo_long), text_file)
    assert out_repo["result"] == "refused" and [e["kind"] for e in out_repo["errors"]] == ["QUOTE"]

    # Short 6-word whole sentence obfuscated in notes
    def notes_short(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][0]["notes"] = short_obf

    out_notes = check_entry(_make_entry(tmp_path / "notes_short", status, notes_short), text_file)
    assert out_notes["result"] == "refused" and [e["kind"] for e in out_notes["errors"]] == ["QUOTE"]


def test_homoglyph_fullwidth_math_and_invisible_folding_in_grounding() -> None:
    # Zero-width / soft-hyphen / word-joiner invisibles in both sentence and paper text
    invisible_six = SHORT_SIX.replace("levels", "lev\u200bels").replace("fixture", "fix\u2060tu\u00adre\ufeff")
    fullwidth_six = SHORT_SIX.replace("FAKE_GENE_7", "\uff26\uff21\uff2b\uff25_\uff27\uff25\uff2e\uff25_\uff17")
    math_six = SHORT_SIX.replace("levels", "\U0001d425\U0001d41e\U0001d42f\U0001d41e\U0001d425\U0001d42c")

    idx = paper_sentence_index(PAPER_TEXT)
    for variant in (
        invisible_six,
        fullwidth_six,
        math_six,
        _cyrillic_obfuscate(SHORT_SIX),
        _greek_obfuscate(SHORT_SIX),
    ):
        assert reproduces_paper_sentence(variant, idx)

    obf_long = _cyrillic_obfuscate(UNANCHORED_LONG).replace("expression", "exp\u200bress\u200fion")
    assert word_runs(obf_long, MAX_ANCHOR_WORDS + 1) & word_runs(PAPER_TEXT, MAX_ANCHOR_WORDS + 1, paper=True)

    # Biological symbols (Greek alpha, beta, mu) stay distinct and are not folded to Latin letters
    folded_bio = fold_lookalikes(BIO_SYMBOL_SENTENCE)
    assert "\u03b1" in folded_bio
    assert reproduces_paper_sentence(BIO_SYMBOL_SENTENCE, idx)
    assert not reproduces_paper_sentence(BIO_SYMBOL_SENTENCE.replace("\u03b1", "\u03b2"), idx)


def test_legitimate_paraphrased_free_text_and_structural_labels_pass(tmp_path: Path) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")

    def edit_fig(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][0]["notes"] = "Paraphrased summary of donor comparison across groups."
        _add_discrepancy(
            docs,
            _paper_statement(),
            _fig_statement("bars show lower signal in treated group", figure_or_table="Extended Data Figure 1"),
        )

    assert check_entry(_make_entry(tmp_path / "fig_ok", "free_to_read_no_reuse", edit_fig), text_file)["result"] == "passed"

    def edit_repo(docs: dict[str, Any]) -> None:
        _add_discrepancy(
            docs,
            _paper_statement(),
            _repo_statement("fixture record states absent in baseline"),
            kind="paper_vs_repository",
        )

    assert check_entry(_make_entry(tmp_path / "repo_ok", "free_to_read_no_reuse", edit_repo), text_file)["result"] == "passed"

    # Distinct biological symbol (beta vs alpha in paper) is not falsely flagged
    def edit_bio(docs: dict[str, Any]) -> None:
        _add_discrepancy(
            docs,
            _paper_statement(),
            _fig_statement("TNF-\u03b2 levels rose 2 \u00b1 1 fold in fixture \u03b2 cells."),
        )

    assert check_entry(_make_entry(tmp_path / "bio_ok", "free_to_read_no_reuse", edit_bio), text_file)["result"] == "passed"


@pytest.mark.parametrize("licence", ["CC-BY-4.0", "CC0-1.0"])
def test_open_access_reuse_entries_still_allow_quotes_and_full_sentences(tmp_path: Path, licence: str) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")

    def edit(docs: dict[str, Any]) -> None:
        docs["paper"]["license"] = licence
        docs["claims"]["claims"][0]["notes"] = SHORT_SIX
        _add_discrepancy(
            docs,
            {"quote": SENTENCES["K152.c04"], "locator": {"section": "Results"}},
            _fig_statement(SHORT_SIX),
        )

    out = check_entry(_make_entry(tmp_path, "open_access_reuse", edit), text_file)
    assert out["result"] == "passed", out["errors"]


@pytest.mark.slow
def test_all_committed_entries_pass_check_entry_without_fetch() -> None:
    exclusions = load_kan116_legacy_exclusions(REPO_ROOT)
    papers_root = REPO_ROOT / "papers"
    entries = select_corpus_sample(
        sorted(p for p in papers_root.glob("*/*") if p.is_dir()),
        pinned_keys=REAL_CORPUS_PINNED_PAPERS,
        key=lambda p: p.relative_to(papers_root).as_posix(),
    )
    assert len(entries) >= 21
    for entry in entries:
        out = check_entry(entry, fetch=False)
        problems = check_stored_paper_exclusions(entry.name, out, exclusions)
        assert not problems, f"{entry}: {problems}"


def test_fold_lookalikes_ordering_scripts_and_tokens_punctuation() -> None:
    # _HOMOGLYPH_TABLE runs before NFKD (preserving lunate sigmas / small dash) and after NFKD (precomposed Cyrillic)
    assert fold_lookalikes("\u03f9\u03f2\ufe58") == "Cc-"
    assert fold_lookalikes("\u0401\u0451\u0407\u0457\u04ae\u04af") == "EeIiYy"
    assert fold_lookalikes("\u2015\u2236\u0589\ua789") == "-:::"

    # Armenian, Cherokee (uppercase & supplement), Cyrillic, Lisu, Coptic, and IPA/Latin small caps fold cleanly
    assert fold_lookalikes("\u0585\u0570\u0578\u057d\u0555\u054f\u0563\u0566\u0582\u0580") == "ohnuOSqqir"
    assert (
        fold_lookalikes(
            "\u13a0\u13a1\u13a5\u13e6\u13aa\u13ac\u13b6\u13bb\u13b7\u13df\u13da\u13d4\u13d9\u13f4\u13c3\u13e2\u13d2\u13d5\u13d7\u13cf\u13de"
        )
        == "DRiKAEGHMCSWVBZPRSJbL"
    )
    assert fold_lookalikes("\uab70\uab71\uab75\uabb6\u0474\u0475\u043a\u043c\u0442\u0251") == "drikVvkmt\u0061"
    assert (
        fold_lookalikes("\ua4ee\ua4d0\ua4da\ua4d3\ua4f0\ua4e9\ua4d6\ua4e6\ua4f2\ua4d9\ua4d7\ua4e1\ua4df\ua4e0\ua4f3\ua4d1\ua4e3\ua4e2\ua4d4\ua4f4\ua4ea\ua4eb\ua4ec")
        == "ABCDEFGvIJKLMNOPRSTUWXY"
    )
    assert fold_lookalikes("\u2c80\u2c81\u2c88\u2c89\u2c92\u2c93\u2c98\u2c9a\u2c9e\u2ca4\u2ca6\u2ca8\u2cac") == "AaEeIiMNOCTYX"
    assert (
        fold_lookalikes("\u1d00\u0299\u1d04\u1d05\u1d07\ua730\u0493\u0262\u029c\u026a\u1d0a\u1d0b\u029f\u1d0d\u0274\u1d0f\u1d18\ua7af\u01eb\u0280\ua731\u1d1b\u1d1c\u1d20\u1d21\u028f\u1d22")
        == "abcdefrghijklmnopqorstuvwyz"
    )

    # Biological Greek symbols remain distinct; Hangul filler U+3164 is stripped (m03)
    assert fold_lookalikes("\u03b1\u03b2\u03b3\u03b4\u03bc\u00b5") == "\u03b1\u03b2\u03b3\u03b4\u03bc\u03bc"
    assert fold_lookalikes("treat\u3164ment") == "treatment"

    # Greek uppercase and expanded UTS #39 confusables (IPA, Cyrillic, Armenian, Coptic, Hebrew, Georgian, etc.)
    assert fold_lookalikes("\u037f\u0391\u0392\u0395\u0396\u0397\u0399\u039a\u039c\u039d\u039f\u03a1\u03a4\u03a5\u03a7\u03f9") == "JABEZHIKMNOPTYXC"
    assert fold_lookalikes("\u0251\u0269\u028b\u0138\u01c0\u2c9f\u2ca3\u0433\u04bd\u0475\u0461\ua647\u0581\u05e1\u10e7\u157d\u212e") == "aiukloprevwigoyxe"

    # Enclosing mark stripped; _tokens keeps whitespace word boundaries while _sentence_tokens splits glued tags
    idx = paper_sentence_index(PAPER_TEXT)
    assert reproduces_paper_sentence(SHORT_SIX.replace("levels", "levels\u20dd"), idx)
    assert _tokens("probed with anti-FAKE_GENE_17 antibody at 1:1000 dilution overnight") == [
        "probed", "with", "antifake_gene_17", "antibody", "at", "11000", "dilution", "overnight",
    ]
    assert _tokens("Sorted fixture cells from donors expressed FAKE_GENE_18(high) levels") == [
        "sorted", "fixture", "cells", "from", "donors", "expressed", "fake_gene_18high", "levels",
    ]
    assert _tokens("FAKE_GENE_14\u02bc's half\u058alife;next/item") == [
        "fake_gene_14s", "halflife", "next", "item",
    ]
    assert _sentence_tokens("Fig2:FAKE_GENE_7 and TNF-alpha(Fig. 2)[1]{ok};next/item") == [
        "fig2", "fake_gene_7", "and", "tnfalpha", "fig", "2", "1", "ok", "next", "item",
    ]
    assert _sentence_tokens("Fig2,FAKE_GENE_7 rose 1.5 fold for 1,000 cases\u2014ok\u3010Fig2\u3011") == [
        "fig2", "fake_gene_7", "rose", "15", "fold", "for", "1000", "casesok", "fig2",
    ]


def _build_adversarial_cases() -> list[tuple[str, Callable[[dict[str, Any]], None], str]]:
    anchor8 = "Patients in cohort Z showed elevated FAKE_GENE_12 expression"
    loc16 = sentence_locator(SPLIT_SIXTEEN, PAPER_TEXT)
    assert loc16 is not None
    split_loc = {**loc16, "short_anchor": anchor8}

    def split_notes(text: str) -> Callable[[dict[str, Any]], None]:
        def edit(docs: dict[str, Any]) -> None:
            docs["claims"]["claims"][0]["locator"].update(split_loc)
            docs["claims"]["claims"][0]["notes"] = text

        return edit

    def fig_disc(quote: str) -> Callable[[dict[str, Any]], None]:
        return lambda docs: _add_discrepancy(docs, _paper_statement(), _fig_statement(quote))

    def repo_disc(quote: str) -> Callable[[dict[str, Any]], None]:
        return lambda docs: _add_discrepancy(
            docs, _paper_statement(), _repo_statement(quote), kind="paper_vs_repository"
        )

    def claim_note(note: str) -> Callable[[dict[str, Any]], None]:
        return lambda docs: docs["claims"]["claims"][0].update(notes=note)

    return [
        (
            "lunate_sigma_u03f2_14w_repo",
            repo_disc(
                "Patients in \u03f2ohort Z showed elevated FAKE_GENE_12 expression "
                "\u03f2ompared with healthy baseline \u03f2ontrols."
            ),
            "fake_gene_12",
        ),
        (
            "lunate_sigma_u03f9_5w_notes",
            claim_note("FAKE_GENE_8 rose in fixture \u03f9ases."),
            "fake_gene_8",
        ),
        (
            "lunate_sigma_u03f2_split_16w",
            split_notes("\u03f2ompared with healthy baseline \u03f2ontrols a\u03f2ross all \u03f2enters."),
            "baseline",
        ),
        (
            "cyrillic_u04af_6w_fig",
            fig_disc(SHORT_SIX_Y.replace("y", "\u04af")),
            "stayed calm",
        ),
        (
            "cyrillic_u04af_split_16w",
            split_notes("compared with health\u04af baseline controls across all centers."),
            "baseline",
        ),
        (
            "armenian_u0585_u0578_14w_repo",
            repo_disc(
                "Patients in c\u0585hort Z showed elevated FAKE_GENE_12 expressi\u0585n "
                "compared with healthy baseli\u0578e controls."
            ),
            "fake_gene_12",
        ),
        (
            "cherokee_6w_fig",
            fig_disc("\u13bb\u13ac\u13aa\u13deTHY mice \u13daT\u13aaYED \u13df\u13aa\u13deM during therapy."),
            "therapy",
        ),
        (
            "smallcaps_6w_notes",
            claim_note("Healthy mice \ua731\u1d1b\u1d00\u028f\u1d07\u1d05 \u1d04\u1d00\u029f\u1d0d during therapy."),
            "therapy",
        ),
        (
            "glued_colon_6w_fig",
            fig_disc("Fig2:" + SHORT_SIX),
            "fake_gene_7",
        ),
        (
            "glued_colon_4w_notes",
            claim_note("Fig2:" + SHORT_FOUR),
            "fake_gene_4",
        ),
        (
            "glued_colon_5w_fig",
            fig_disc("Fig2:" + SHORT_FIVE),
            "fake_gene_8",
        ),
        (
            "glued_modifier_colon_4w_repo",
            repo_disc("Fig2\ua789" + SHORT_FOUR),
            "fake_gene_4",
        ),
        (
            "glued_horizontal_bar_4w_notes",
            claim_note("Fig2\u2015" + SHORT_FOUR),
            "fake_gene_4",
        ),
        (
            "glued_colon_8w_repo",
            repo_disc("Fig2:" + SHORT_EIGHT),
            "fake_gene_8",
        ),
        (
            "glued_colon_bracket_10w_fig",
            fig_disc("Fig2:" + LONG_TEN[:-1] + "[1]."),
            "fake_gene_10",
        ),
        (
            "glued_paren_6w_notes",
            claim_note(SHORT_SIX[:-1] + "(Fig. 2)."),
            "fake_gene_7",
        ),
        (
            "spaced_paren_5w_notes",
            claim_note(SHORT_FIVE[:-1] + " (Fig. 2)."),
            "fake_gene_8",
        ),
        (
            "single_newline_5w_notes",
            claim_note("Summary\n" + SHORT_FIVE),
            "fake_gene_8",
        ),
        # Glued comma, period, em-dash, hyphen, CJK brackets, modifier colon, decimal/parens, and \r
        (
            "glued_comma_10w_fig",
            fig_disc("Fig2," + LONG_TEN[:-1] + ",Fig2."),
            "fake_gene_10",
        ),
        (
            "glued_emdash_10w_repo",
            repo_disc("Fig2\u2014" + LONG_TEN[:-1] + "\u2014Fig2."),
            "fake_gene_10",
        ),
        (
            "glued_hyphen_10w_notes",
            claim_note("Fig2-" + LONG_TEN[:-1] + "-Fig2."),
            "fake_gene_10",
        ),
        (
            "glued_comma_6w_fig",
            fig_disc("Fig2," + SHORT_SIX),
            "fake_gene_7",
        ),
        (
            "glued_comma_8w_repo",
            repo_disc("Fig2," + SHORT_EIGHT),
            "fake_gene_8",
        ),
        (
            "glued_emdash_6w_notes",
            claim_note("Fig2\u2014" + SHORT_SIX),
            "fake_gene_7",
        ),
        (
            "glued_emdash_4w_fig",
            fig_disc("Fig2\u2014" + SHORT_FOUR[:-1] + "\u2014Fig2."),
            "fake_gene_4",
        ),
        (
            "glued_hyphen_4w_repo",
            repo_disc("Fig2-" + SHORT_FOUR[:-1] + "-Fig2."),
            "fake_gene_4",
        ),
        (
            "glued_cjk_brackets_6w_fig",
            fig_disc("\u3010Fig2\u3011" + SHORT_SIX),
            "fake_gene_7",
        ),
        (
            "glued_modifier_colon_6w_notes",
            claim_note("Fig2\ua789" + SHORT_SIX),
            "fake_gene_7",
        ),
        (
            "glued_period_whole_repo",
            repo_disc("Note." + UNANCHORED_LONG[:-1] + ".end"),
            "fake_gene_12",
        ),
        (
            "glued_comma_whole_fig",
            fig_disc("Note," + UNANCHORED_LONG[:-1] + ",end"),
            "fake_gene_12",
        ),
        (
            "split_16w_plain_tail",
            split_notes("compared with healthy baseline controls across all centers."),
            "baseline",
        ),
        (
            "glued_emdash_whole_unanchored_repo",
            repo_disc("Note\u2014" + UNANCHORED_LONG[:-1] + "\u2014end"),
            "fake_gene_12",
        ),
        (
            "glued_lookalike_colons_and_bar_6w_fig",
            fig_disc("Fig2\u2236" + SHORT_SIX),
            "fake_gene_7",
        ),
        (
            "glued_armenian_colon_6w_notes",
            claim_note("Fig2\u0589" + SHORT_SIX),
            "fake_gene_7",
        ),
        (
            "glued_horizontal_bar_6w_repo",
            repo_disc("Fig2\u2015" + SHORT_SIX),
            "fake_gene_7",
        ),
        (
            "contained_tail_no_trailing_words_notes",
            claim_note("Record summary reports that " + SHORT_SIX[:-1]),
            "fake_gene_7",
        ),
        (
            "greek_upper_6w_fig",
            fig_disc(
                SHORT_SIX_Y.replace("Healthy", "He\u0391lthy")
                .replace("mice", "\u039cice")
                .replace("stayed", "st\u0391yed")
                .replace("calm", "\u03f9\u0391lm")
                .replace("therapy", "\u03a4\u0397\u0395r\u0391\u03a1\u03a5")
            ),
            "therapy",
        ),
        (
            "lookalike_apos_prime_u2032_notes",
            claim_note(SHORT_APOS_HYPHEN.replace("'", "\u2032")),
            "fake_gene_14",
        ),
        (
            "lookalike_apos_turned_comma_u02bb_fig",
            fig_disc(SHORT_APOS_HYPHEN.replace("'", "\u02bb")),
            "fake_gene_14",
        ),
        (
            "lookalike_apos_mod_u02bc_repo",
            repo_disc(SHORT_APOS_HYPHEN.replace("'", "\u02bc")),
            "fake_gene_14",
        ),
        (
            "lookalike_apos_backtick_and_acute_notes",
            claim_note(SHORT_APOS_HYPHEN.replace("'", "`").replace("-", "\u00b4")),
            "fake_gene_14",
        ),
        (
            "lookalike_hyphen_mod_minus_u02d7_fig",
            fig_disc(SHORT_APOS_HYPHEN.replace("-", "\u02d7")),
            "fake_gene_14",
        ),
        (
            "lookalike_hyphen_armenian_u058a_repo",
            repo_disc(SHORT_APOS_HYPHEN.replace("-", "\u058a")),
            "fake_gene_14",
        ),
        (
            "lookalike_hyphen_two_em_u2e3a_and_double_u30a0_notes",
            claim_note(SHORT_APOS_HYPHEN.replace("'", "\u2e3a").replace("-", "\u30a0")),
            "fake_gene_14",
        ),
        (
            "uts39_ipa_iota_u0269_8w_notes",
            claim_note(SHORT_EIGHT.replace("fixture", "f\u0269xture")),
            "fake_gene_8",
        ),
        (
            "uts39_kra_u0138_6w_fig",
            fig_disc(SHORT_EIGHT.replace("markedly", "mar\u0138edly")),
            "fake_gene_8",
        ),
        (
            "uts39_click_u01c0_6w_repo",
            repo_disc(SHORT_SIX.replace("levels", "\u01c0evels")),
            "fake_gene_7",
        ),
        (
            "uts39_cyrillic_ghe_che_omega_iota_6w_notes",
            claim_note(
                SHORT_SIX.replace("after", "afte\u0433")
                .replace("levels", "l\u04bdvels")
                .replace("fell", "fe\u01c0\u01c0")
            ),
            "fake_gene_7",
        ),
        (
            "uts39_armenian_co_hebrew_samekh_georgian_qar_notes",
            claim_note(
                SHORT_FIVE.replace("rose", "r\u05e1se")
                .replace("in", "\ua647n")
                .replace("fixture", "fi\u157dture")
                .replace("cases", "\u0581ases")
                + " " + SHORT_SIX_Y.replace("therapy", "therap\u10e7")
            ),
            "therapy",
        ),
        (
            "uts39_canadian_hk_u157d_estimated_u212e_coptic_ro_fig",
            fig_disc(
                SHORT_SIX.replace("fixture", "fi\u157dture")
                .replace("treatment", "tr\u212eatment")
                + " " + SHORT_SIX_Y.replace("therapy", "thera\u2ca3y")
            ),
            "fake_gene_7",
        ),
        (
            "decimal_5w_glued_paren_fig",
            fig_disc(SHORT_DECIMAL[:-1] + "(Fig. 2)."),
            "fake_gene_7",
        ),
        (
            "internal_parens_5w_glued_paren_notes",
            claim_note(SHORT_PARENS[:-1] + "(Fig. 2)."),
            "fake_gene_4",
        ),
        (
            "escaped_cr_5w_notes",
            claim_note("Summary\r" + SHORT_FIVE),
            "fake_gene_8",
        ),
        # Expanded homoglyph scripts (Cherokee, IPA alpha, Cyrillic izhitsa/smalls, Armenian reh, Lisu, Coptic)
        (
            "split_16w_cherokee_u13a5",
            split_notes("compared with healthy basel\u13a5ne controls across all centers."),
            "baseline",
        ),
        (
            "split_16w_latin_alpha_u0251",
            split_notes("compared with he\u0251lthy baseline controls across all centers."),
            "baseline",
        ),
        (
            "cherokee_u13a1_u13a5_u13e6_6w_fig",
            fig_disc("Healthy m\u13a5ce stayed \u13dfalm du\u13a1ing therapy."),
            "therapy",
        ),
        (
            "cherokee_u13a0_u13e6_14w_repo",
            repo_disc(
                "Patients in cohort Z showed elevate\u13a0 FA\u13e6E_GENE_12 expression "
                "compare\u13a0 with healthy baseline controls."
            ),
            "fake_gene_12",
        ),
        (
            "latin_alpha_u0251_6w_notes",
            claim_note("He\u0251lthy mice st\u0251yed c\u0251lm during ther\u0251py."),
            "therapy",
        ),
        (
            "cyrillic_izhitsa_u0475_6w_fig",
            fig_disc("FAKE_GENE_7 le\u0475els fell after fixture treatment."),
            "fake_gene_7",
        ),
        (
            "cyrillic_kmt_6w_repo",
            repo_disc("FAKE_GENE_7 levels fell af\u0442er fix\u0442ure \u0442rea\u0442\u043cent."),
            "fake_gene_7",
        ),
        (
            "armenian_u0580_14w_notes",
            claim_note(
                "Patients in coho\u0580t Z showed elevated FAKE_GENE_12 exp\u0580ession "
                "compa\u0580ed with healthy baseline cont\u0580ols."
            ),
            "fake_gene_12",
        ),
        (
            "lisu_6w_fig",
            fig_disc("Healthy mice stayed \ua4da\ua4ee\ua4e1\ua4df during therapy."),
            "therapy",
        ),
        (
            "coptic_14w_repo",
            repo_disc(
                "\u2ca0atients in \u2ca5ohort Z showed elevated FAKE_GENE_12 expression "
                "\u2ca5ompared with healthy baseline \u2ca5ontrols."
            ),
            "fake_gene_12",
        ),
    ]


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
@pytest.mark.parametrize(("case_name", "edit_fn", "forbidden_echo"), _build_adversarial_cases())
def test_nonreuse_refuses_adversarial_bypasses_without_echoing_paper_text(
    tmp_path: Path,
    status: str,
    case_name: str,
    edit_fn: Callable[[dict[str, Any]], None],
    forbidden_echo: str,
) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")

    out = check_entry(_make_entry(tmp_path / case_name, status, edit_fn), text_file)
    assert out["result"] == "refused", f"{case_name} ({status}) unexpectedly passed"
    assert [e["kind"] for e in out["errors"]] == ["QUOTE"]
    msg = out["errors"][0]["message"].lower()
    assert forbidden_echo not in msg
    assert "healthy" not in msg and "fixture" not in msg


def test_sentence_sha256_and_normalize_text_unchanged_and_multiline_note_passes(tmp_path: Path) -> None:
    # normalize_text and sentence_sha256 must NOT fold homoglyphs or change existing hashes
    raw = "\u03f9\u03f2\u04af\u0585\u13aa\u13a0\u13a1\u13a5\u13e6\u0251\u0475\u0580\ua4d0\u2c80\ua789"
    assert normalize_text(raw) == raw
    expected_hash = hashlib.sha256(normalize_text(SHORT_SIX).lower().encode("utf-8")).hexdigest()
    assert expected_hash == "8404f651babe870a7446db98ece5ef5715396812b3103d673d99692c21243a79"
    assert sentence_sha256(SHORT_SIX) == expected_hash
    assert sentence_sha256(SHORT_SIX.replace("e", "\u0435")) != expected_hash
    assert sentence_sha256(SHORT_SIX_Y.replace("y", "\u04af")) != sentence_sha256(SHORT_SIX_Y)

    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")

    def edit_multiline(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][0]["notes"] = (
            "First line paraphrases cohort differences.\n"
            "Second line summarizes direction of change across donor groups."
        )

    out = check_entry(_make_entry(tmp_path / "multiline_ok", "free_to_read_no_reuse", edit_multiline), text_file)
    assert out["result"] == "passed", out["errors"]

    # Honest 8-word short_anchor containing normal hyphenated scientific terms passes without over-splitting
    hyphen_loc = sentence_locator(HYPHEN_SAFE_SENTENCE, PAPER_TEXT)
    assert hyphen_loc is not None
    eight_hyphen_anchor = " ".join(HYPHEN_SAFE_SENTENCE.split()[:8])

    def edit_hyphen_anchor(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][0]["locator"].update({**hyphen_loc, "short_anchor": eight_hyphen_anchor})

    out_hyphen = check_entry(_make_entry(tmp_path / "hyphen_anchor_ok", "free_to_read_no_reuse", edit_hyphen_anchor), text_file)
    assert out_hyphen["result"] == "passed", out_hyphen["errors"]


def test_structural_labels_three_word_floor_and_eight_word_ratios_pass(tmp_path: Path) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")

    # Three-word sentences stay below MIN_WHOLE_SENTENCE_WORDS (4) and pass in free text
    idx = paper_sentence_index(PAPER_TEXT)
    assert not reproduces_paper_sentence(SHORT_THREE, idx)

    def edit_three_words(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][0]["notes"] = SHORT_THREE
        _add_discrepancy(docs, _paper_statement(), _fig_statement(SHORT_THREE))

    out_three = check_entry(_make_entry(tmp_path / "three_ok", "free_to_read_no_reuse", edit_three_words), text_file)
    assert out_three["result"] == "passed", out_three["errors"]

    # Honest structural labels matching headings / caption titles / source-data file paragraphs pass
    def edit_labels(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][0]["locator"]["section"] = STRUCTURAL_HEADING
        docs["claims"]["claims"][0]["locator"]["figure_or_table"] = STRUCTURAL_HEADING
        docs["experiments"]["experiments"][0]["locator"] = STRUCTURAL_HEADING
        docs["experiments"]["experiments"][0]["data_availability"] = {
            "kind": "source_data_file",
            "accession_or_file": STRUCTURAL_FILE,
        }
        _add_discrepancy(
            docs,
            _paper_statement(),
            {
                "quote": "fixture record states absent",
                "repository": "GEO",
                "accession": "GSE000000",
                "field": STRUCTURAL_FILE,
            },
            kind="paper_vs_repository",
        )

    out_labels = check_entry(_make_entry(tmp_path / "labels_ok", "free_to_read_no_reuse", edit_labels), text_file)
    assert out_labels["result"] == "passed", out_labels["errors"]

    # Structural labels still cannot hold 9+ consecutive paper words
    def edit_long_label(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][0]["locator"]["section"] = UNANCHORED_LONG

    out_long_label = check_entry(_make_entry(tmp_path / "long_label_bad", "free_to_read_no_reuse", edit_long_label), text_file)
    assert out_long_label["result"] == "refused" and out_long_label["errors"][0]["kind"] == "QUOTE"

    # 8-word anchors and notes containing ratios (1:1000) or glued brackets (FAKE_GENE_18(high)) pass
    anchor_ratio = " ".join(LONG_RATIO.split()[3:11])
    anchor_bracket = " ".join(LONG_GLUED_BRACKET.split()[:8])
    assert len(anchor_ratio.split()) == 8 and len(anchor_bracket.split()) == 8
    loc_ratio = sentence_locator(LONG_RATIO, PAPER_TEXT)
    loc_bracket = sentence_locator(LONG_GLUED_BRACKET, PAPER_TEXT)
    assert loc_ratio and loc_bracket

    def edit_ratio(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][2]["locator"].update({**loc_ratio, "short_anchor": anchor_ratio})
        docs["claims"]["claims"][0]["notes"] = anchor_ratio

    assert check_entry(_make_entry(tmp_path / "ratio_ok", "free_to_read_no_reuse", edit_ratio), text_file)["result"] == "passed"

    def edit_bracket(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][2]["locator"].update({**loc_bracket, "short_anchor": anchor_bracket})
        docs["claims"]["claims"][0]["notes"] = anchor_bracket

    assert check_entry(_make_entry(tmp_path / "bracket_ok", "free_to_read_no_reuse", edit_bracket), text_file)["result"] == "passed"


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
def test_nonreuse_refuses_whole_sentence_in_experiments_paper_and_links(tmp_path: Path, status: str) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")

    # experiments.yaml: contexts[*].age_or_stage
    def edit_exp_context(docs: dict[str, Any]) -> None:
        docs["experiments"]["contexts"][0]["age_or_stage"] = SHORT_FOUR

    out_exp = check_entry(_make_entry(tmp_path / "exp_ctx", status, edit_exp_context), text_file)
    assert out_exp["result"] == "refused" and out_exp["errors"][0]["kind"] == "QUOTE"
    assert "experiments.yaml: $.contexts[0].age_or_stage" in out_exp["errors"][0]["message"]

    # paper.yaml: journal
    def edit_paper_journal(docs: dict[str, Any]) -> None:
        docs["paper"]["journal"] = SHORT_FIVE

    out_paper = check_entry(_make_entry(tmp_path / "paper_j", status, edit_paper_journal), text_file)
    assert out_paper["result"] == "refused" and out_paper["errors"][0]["kind"] == "QUOTE"
    assert "paper.yaml: $.journal" in out_paper["errors"][0]["message"]

    # links.yaml: links[*].notes
    entry_links = _make_entry(tmp_path / "links_n", status)
    (entry_links / "links.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.4",
                "paper_id": PMCID,
                "links": [
                    {
                        "claim_id": "K152.c01",
                        "contrast_id": "c01",
                        "link_status": "proposed",
                        "link_type": "same_experiment",
                        "variable_match": "exact",
                        "context_match": "exact",
                        "modality_match": "same",
                        "feature_id": "FAKE_GENE_1",
                        "notes": SHORT_FOUR,
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    out_links = check_entry(entry_links, text_file)
    assert out_links["result"] == "refused" and out_links["errors"][0]["kind"] == "QUOTE"
    assert "links.yaml: $.links[0].notes" in out_links["errors"][0]["message"]


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
@pytest.mark.parametrize("field_target", ["claims_notes", "figure_quote"])
@pytest.mark.parametrize(
    ("case_name", "payload", "forbidden_echo"),
    [
        ("emdash_lead_6w_apos_hyphen", f"Fig2\u2014{SHORT_APOS_HYPHEN}", "half-life"),
        ("hyphen_lead_6w_apos_hyphen", f"Fig2-{SHORT_APOS_HYPHEN}", "half-life"),
        ("emdash_trail_6w_apos_hyphen", f"{SHORT_APOS_HYPHEN[:-1]}\u2014Fig2.", "half-life"),
        ("emdash_lead_4w_hyphen", f"Fig2\u2014{HYPHEN_FOUR}", "tnf-alpha"),
        ("emdash_lead_9w_hyphen", f"Summary\u2014{HYPHEN_NINE}", "tnf-alpha"),
        ("emdash_both_10w_hyphen", f"Fig2\u2014{HYPHEN_SAFE_SENTENCE[:-1]}\u2014Fig2.", "il-1beta"),
        ("emdash_both_10w_bio_greek", f"Fig2\u2014{BIO_SYMBOL_SENTENCE[:-1]}\u2014Fig2.", "fixture"),
        ("hyphen_both_4w_hyphen", f"Fig2-{HYPHEN_FOUR[:-1]}-Fig2.", "tnf-alpha"),
        ("hyphen_both_10w_hyphen", f"Fig2-{HYPHEN_SAFE_SENTENCE[:-1]}-Fig2.", "il-1beta"),
        (
            "emdash_contained_extra_words_10w",
            f"Fig2\u2014Prefix {HYPHEN_SAFE_SENTENCE[:-1]} suffix\u2014Fig2.",
            "il-1beta",
        ),
        (
            "hyphen_contained_extra_words_10w",
            f"Fig2-Prefix {HYPHEN_SAFE_SENTENCE[:-1]} suffix-Fig2.",
            "il-1beta",
        ),
    ],
)
def test_nonreuse_refuses_glued_dash_tags_with_internal_hyphens(
    tmp_path: Path,
    status: str,
    field_target: str,
    case_name: str,
    payload: str,
    forbidden_echo: str,
) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")

    def edit(docs: dict[str, Any]) -> None:
        if field_target == "claims_notes":
            docs["claims"]["claims"][0]["notes"] = payload
        else:
            _add_discrepancy(docs, _paper_statement(), _fig_statement(payload))

    out = check_entry(_make_entry(tmp_path / f"{case_name}_{field_target}", status, edit), text_file)
    assert out["result"] == "refused", f"{case_name} ({status}, {field_target}) passed"
    assert [e["kind"] for e in out["errors"]] == ["QUOTE"]
    msg = out["errors"][0]["message"].lower()
    expected_path = "claims[0].notes" if field_target == "claims_notes" else "discrepancies[0].statements[1].quote"
    assert expected_path in out["errors"][0]["message"]
    assert forbidden_echo not in msg
    assert "fixture" not in msg


def test_confusables_l_class_latin_with_scan_and_dash_apostrophe_letters() -> None:
    # UTS #39 I/l-class members fold to 'I' in fold_lookalikes (preserving word tokens) and 'l' in skeleton, plus U+01C1 -> 'll'
    assert fold_lookalikes("\u0399\u0406\u04c0\ua4f2\u2160\u03aa\u0407") == "IIIIIII"
    assert _skeleton_with_bounds("\u0399\u0406\u04c0\ua4f2\u2160\u03aa\u0407")[0] == "lllllll"
    assert fold_lookalikes("\u01c1") == "ll"
    # Stroked/barred Latin, Greek/Cyrillic/Latin epsilon, Nd zeros, modifier apostrophes, dash-shaped letters
    assert fold_lookalikes("\u00f8\u0142\u0111\u0127\u0268\u0275\u0247\u03b5\u0454\u025b\u1c50\u1810") == "oldhioeeeeoo"
    assert fold_lookalikes("\u02bf\u02ee\u02ba\u30fc\u4e00\u3161\u1428\u30a0") == "'''-----"

    # Programmatic Unicode scan: LATIN ... LETTER X WITH ... and Nd zeros fold to ASCII; scientific Greek stays excluded
    for cp in range(0x00A0, 0x30000):
        ch = chr(cp)
        if ch in EXCLUDED_SCIENTIFIC_GREEK:
            if ch != "\u00b5":
                assert fold_lookalikes(ch) == ch
            continue
        name = unicodedata.name(ch, "")
        if not name or unicodedata.category(ch).startswith(("C", "Z")):
            continue
        if unicodedata.category(ch) == "Nd" and unicodedata.digit(ch, None) == 0:
            assert fold_lookalikes(ch).lower() in ("o", "0"), f"U+{cp:04X} {name}"
            assert _skeleton_with_bounds(ch)[0] == "o", f"U+{cp:04X} {name}"
        elif name.startswith("LATIN ") and ("WITH " in name or "BARRED " in name):
            if re.match(
                r"^LATIN (?:(?:CAPITAL|SMALL) )?(?:LETTER )?(?:SMALL CAPITAL )?"
                r"(?:LETTER )?(?:TURNED |REVERSED |SCRIPT |BLACKLETTER |OPEN |DOTLESS |STRETCHED |SIDEWAYS |BARRED |CLOSED )*"
                r"([A-Z])(?:$| )",
                name,
            ):
                assert fold_lookalikes(ch).isascii(), f"U+{cp:04X} {name}"


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
def test_nonreuse_refuses_skeleton_lookalikes_and_universal_glued_marks(tmp_path: Path, status: str) -> None:
    eight_b = "FAKE_GENE_15 pups gained weight very quickly over summer."
    text_file = tmp_path / "paper.txt"
    text_file.write_text(
        PAPER_TEXT + f"\n{eight_b}\nCrease was observed in mice.\n",
        encoding="utf-8",
    )

    lookalike_variants = [
        eight_b.replace("quickly", "quickIy"),
        eight_b.replace("quickly", "quick1y"),
        eight_b.replace("over", "0ver"),
        eight_b.replace("summer", "surnmer"),
        eight_b.replace("quickly", "quick|y"),
        eight_b.replace("quickly", "quick\u04c0y"),
        eight_b.replace("quickly", "quick\u0399y"),
        eight_b.replace("quickly", "quick\ua4f2y"),
        eight_b.replace("quickly", "quick\u2160y"),
        eight_b.replace("over", "\u00f8ver"),
        eight_b.replace("quickly", "quick\u0142y"),
        eight_b.replace("weight", "weig\u0127t"),
        eight_b.replace("gained", "ga\u0268ned"),
        eight_b.replace("over", "\u0275ver"),
        eight_b.replace("weight", "w\u03b5ight"),
        eight_b.replace("weight", "w\u0454ight"),
        eight_b.replace("weight", "w\u025bight"),
        eight_b.replace("over", "\u1c50ver"),
        eight_b.replace("over", "\u1810ver"),
        SHORT_APOS_HYPHEN.replace("'", "\u02bf"),
        SHORT_APOS_HYPHEN.replace("'", "\u02ee"),
        SHORT_APOS_HYPHEN.replace("'", "\u02ba"),
        SHORT_APOS_HYPHEN.replace("-", "\u30fc"),
        SHORT_APOS_HYPHEN.replace("-", "\u4e00"),
        SHORT_APOS_HYPHEN.replace("-", "\u3161"),
        SHORT_APOS_HYPHEN.replace("-", "\u1428"),
        SHORT_APOS_HYPHEN.replace("-", "\u30a0"),
        "Note that Fig2-" + SHORT_APOS_HYPHEN,
        SHORT_APOS_HYPHEN[:-1] + "-Fig2 in panel A.",
        "Fig 2-" + SHORT_APOS_HYPHEN,
        "Fig2-PanelA-" + SHORT_APOS_HYPHEN,
        "Fig2|" + SHORT_EIGHT[:-1] + "|Fig2.",
        "Fig2_" + SHORT_SIX,
        "Fig2\u00d7" + SHORT_SIX,
        "Fig2*" + SHORT_SIX,
        "Fig2\u2192" + SHORT_SIX,
        SHORT_SIX[:-1] + "'Fig2.",
    ]
    for i, val in enumerate(lookalike_variants):
        out = check_entry(
            _make_entry(tmp_path / f"v_{i}", status, lambda d, v=val: d["claims"]["claims"][0].__setitem__("notes", v)),
            text_file,
        )
        assert out["result"] == "refused", f"variant {i} passed: {val!r}"
        assert [e["kind"] for e in out["errors"]] == ["QUOTE"]

    # Boundary safety: mid-word substring ('increase' vs 'crease') must NOT trigger a false refusal
    out_midword = check_entry(
        _make_entry(
            tmp_path / "midword_ok",
            status,
            lambda d: d["claims"]["claims"][0].__setitem__("notes", "No increase was observed in mice."),
        ),
        text_file,
    )
    assert out_midword["result"] == "passed", out_midword["errors"]


def test_word_runs_and_pooled_preserve_token_invariants_while_counting_symbol_tokens(tmp_path: Path) -> None:
    # word_runs and covers_consecutive_words preserve _tokens without ASCII 1/i/0/rn folding so 1:1000 & TNF-alpha stay safe
    assert word_runs("probed with anti-FAKE_GENE_17 antibody at 1:1000 dilution overnight", 9) == set()
    pm_sentence = "Fixture plasma FAKE_GENE_19 was 5 \u00b1 2 units in treated fixture donors overall."
    minus_sentence = "Fixture plasma FAKE_GENE_19 was 5 \u2212 2 units in treated fixture donors overall."
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT + f"\n{pm_sentence}\n{minus_sentence}\n", encoding="utf-8")

    for i, val in enumerate([
        "Fixture plasma FAKE_GENE_19 was 5 \u00b1 2 units in",
        "Fixture plasma FAKE_GENE_19 was 5 \u2212 2 units in",
        "Fixture plasma FAKE_GENE_19 was 5 2 units in treated",
    ]):
        out = check_entry(
            _make_entry(tmp_path / f"sym_{i}", "free_to_read_no_reuse", lambda d, v=val: d["claims"]["claims"][1].__setitem__("notes", v)),
            text_file,
        )
        assert out["result"] == "refused", f"9-word symbol window {i} passed"

    # 8-word honest note containing lone symbol still passes
    out_ok = check_entry(
        _make_entry(
            tmp_path / "sym_8_ok",
            "free_to_read_no_reuse",
            lambda d: d["claims"]["claims"][1].__setitem__("notes", "Fixture plasma FAKE_GENE_19 was 5 \u00b1 2 units"),
        ),
        text_file,
    )
    assert out_ok["result"] == "passed", out_ok["errors"]


def test_structural_labels_headings_pooled_nine_word_key_echo_and_internal_hyphens(tmp_path: Path) -> None:
    # Include a standalone heading (not in caption), a [label], and a 4-word sentence for internal-hyphen check (h06)
    extra_text = (
        PAPER_TEXT
        + "\n## FAKE_GENE_21 unique heading title\n"
        + "Body text about FAKE_GENE_21.\n\n"
        + "[Extended Data Figure 2 Panel A]\n"
        + "beta levels stayed flat.\n"
    )
    text_file = tmp_path / "paper.txt"
    text_file.write_text(extra_text, encoding="utf-8")

    # Kills m25 & m26: notes equal to a standalone # heading or [...] label pass
    def edit_heading_and_label_notes(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][0]["notes"] = "FAKE_GENE_21 unique heading title"
        docs["claims"]["claims"][1]["notes"] = "Extended Data Figure 2 Panel A"
        # Kills p08: datasets[*].repository matching a structural file label passes
        docs["experiments"]["experiments"][0]["datasets"] = [{
            "dataset_id": "GSE000001",
            "use": "reused",
            "described_as": "fixture cohort dataset",
            "source_kind": "repository",
            "locatable": True,
            "repository": STRUCTURAL_FILE,
        }]
        # Kills h06: internal hyphen in 4-word honest note is not split into separate 4-word piece
        docs["claims"]["claims"][2]["notes"] = "anti-TNF-beta levels stayed flat."

    out_ok = check_entry(_make_entry(tmp_path / "ok_struct", "free_to_read_no_reuse", edit_heading_and_label_notes), text_file)
    assert out_ok["result"] == "passed", out_ok["errors"]

    # Kills p11: 9-word strict prefix of SPLIT_SIXTEEN (not a whole sentence) in locator.section is refused
    nine_prefix = " ".join(SPLIT_SIXTEEN[:-1].split()[:9])
    out_p11 = check_entry(
        _make_entry(
            tmp_path / "p11_bad",
            "free_to_read_no_reuse",
            lambda d: d["claims"]["claims"][0]["locator"].__setitem__("section", nine_prefix),
        ),
        text_file,
    )
    assert out_p11["result"] == "refused"
    assert "claims[0].locator.section" in out_p11["errors"][0]["message"]

    # Kills p12: 5 words in locator.section + adjacent 5 words in notes of SPLIT_SIXTEEN (pooled) is refused
    w16 = SPLIT_SIXTEEN[:-1].split()
    def edit_pooled_label(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][0]["locator"]["section"] = " ".join(w16[:5])
        docs["claims"]["claims"][0]["notes"] = " ".join(w16[5:10])

    out_p12 = check_entry(_make_entry(tmp_path / "p12_bad", "free_to_read_no_reuse", edit_pooled_label), text_file)
    assert out_p12["result"] == "refused"

    # Kills F11 & F14: body sentences stuffed into locator.section (glued comma, ASCII I, or 8-word body) are refused
    for name, val in [
        ("comma_16", " ".join(w16[:8]) + "," + " ".join(w16[8:]) + "."),
        ("ascii_I", SPLIT_SIXTEEN.replace("controls", "contr0ls")),
        ("eight_body", SHORT_EIGHT),
    ]:
        out_lbl = check_entry(
            _make_entry(
                tmp_path / f"lbl_{name}",
                "free_to_read_no_reuse",
                lambda d, v=val: d["claims"]["claims"][0]["locator"].__setitem__("section", v),
            ),
            text_file,
        )
        assert out_lbl["result"] == "refused", f"{name} passed in locator.section"

    # Kills p10: qualifiers key named like a structural path does not exempt its value
    out_p10 = check_entry(
        _make_entry(
            tmp_path / "p10_bad",
            "free_to_read_no_reuse",
            lambda d: d["claims"]["claims"][0].__setitem__(
                "qualifiers", {"claims.yaml: $.claims[0].locator.section": STRUCTURAL_HEADING}
            ),
        ),
        text_file,
    )
    assert out_p10["result"] == "refused"

    # Kills F12 & r02: qualifiers key holding a whole sentence is refused without echoing the key
    for q_idx, key_sent in enumerate([SHORT_SIX[:-1], SHORT_SIX, SHORT_EIGHT, UNANCHORED_LONG]):
        out_r02 = check_entry(
            _make_entry(
                tmp_path / f"r02_{q_idx}",
                "free_to_read_no_reuse",
                lambda d, s=key_sent: d["claims"]["claims"][0].__setitem__("qualifiers", {s: "yes"}),
            ),
            text_file,
        )
        assert out_r02["result"] == "refused"
        msg = out_r02["errors"][0]["message"]
        assert "qualifiers.<key 1>" in msg
        core = " ".join(key_sent.split()[1:4]).lower()
        assert core not in msg.lower()


def test_strip_outer_bracket_tags_linear_time_on_unclosed_input() -> None:
    def min_sec(s: str) -> float:
        best = float("inf")
        for _ in range(5):
            t0 = time.perf_counter()
            res = _strip_outer_bracket_tags(s)
            dt = time.perf_counter() - t0
            assert res == s or s.startswith("(")
            if dt < best:
                best = dt
        return best

    unclosed_500 = "word " + "(a) " * 124 + "(a"
    unclosed_2000 = "word " + "(a) " * 499 + "(a"
    assert _strip_outer_bracket_tags(unclosed_2000) == unclosed_2000
    assert min_sec(unclosed_2000) < max(min_sec(unclosed_500) * 10.0, 0.002)

    nested_500 = "(" * 250 + ")" * 250
    nested_2000 = "(" * 1000 + ")" * 1000
    assert _strip_outer_bracket_tags(nested_2000) == ""
    assert min_sec(nested_2000) < max(min_sec(nested_500) * 10.0, 0.002)

    assert _strip_outer_bracket_tags("(A) (B) text (Fig 1)") == "text"


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
def test_r7_space_removal_marks_pipes_short_skeleton_and_digraphs(tmp_path: Path, status: str) -> None:
    extra_text = (
        PAPER_TEXT
        + "\nABCD EFGH IJKL MNOP.\n"
        + "A B C D E F.\n"
        + "Clean mouse liver samples stayed completely normal.\n"
        + "Full weight gain occurred later.\n"
        + "Note: FAKE_GENE_4 levels stayed flat.\n"
        + "Xyzab cdefgh ijklm uv.\n\n"
        + "ab cd ef gh ij klm.\n"
    )
    text_file = tmp_path / "paper.txt"
    text_file.write_text(extra_text, encoding="utf-8")

    # F17, F18, F19, F20, F21, F1c, and F24 mutant killers (k05, k10, k16-k20, m03, m32)
    refused_variants = [
        # F17: space replaced by '-', '_', or removed across 4-13w sentences
        SHORT_FOUR[:-1].replace(" ", "-") + ".",
        SHORT_FOUR[:-1].replace(" ", "_") + ".",
        SHORT_FOUR[:-1].replace(" ", ""),
        "ABCD-EFGH-IJKL-MNOP.",
        SHORT_SIX[:-1].replace(" ", "-") + ".",
        LONG_TEN[:-1].replace(" ", "-") + ".",
        "A-B-C-D-E-F.",
        # F18: mark-shaped modifier / non-ASCII glue letters & Hangul filler inside word (m03)
        SHORT_FOUR[:-1].replace(" ", "\u02cd"),
        SHORT_FOUR[:-1].replace(" ", "\u02c9"),
        SHORT_FOUR[:-1].replace(" ", "\u02cc"),
        SHORT_FOUR[:-1].replace(" ", "\u02d1"),
        SHORT_FOUR[:-1].replace(" ", "\u02c6"),
        SHORT_FOUR[:-1].replace(" ", "\u0640"),
        SHORT_FOUR[:-1].replace(" ", "\u3005"),
        SHORT_FOUR[:-1].replace(" ", "\u1173"),
        # F19: prefix/suffix tag glued with no mark (len >= 18 skeleton)
        "Fig2" + SHORT_SIX,
        "Note: " + SHORT_SIX[:-1] + "Fig2.",
        # F20: '|' used both as separator and as 'l' in the same field (k16-k20)
        "Note: FAKE_GENE_4 |eve|s stayed f|at.",
        "Summary\nFAKE_GENE_4 |evels stayed flat.",
        "Fig2|FAKE_GENE_7 |eve|s fe|| after fixture treatment.",
        # F21 & m32: 6-word sentence under 18 skeleton chars inside longer prose with 1/0/I lookalikes
        "Summary: " + SHORT_SIX_Y.replace("calm", "caIm").replace("during", "dur1ng") + " More context.",
        "Summary: A B C D E F. More context.",
        # F1c: 'cl' -> 'd' and U+01C1 -> 'll', plus 'vv' -> 'w' (k05) and 18-char boundary (k10)
        "dean mouse liver samples stayed completely normal.",
        "Note: dean mouse liver samples stayed completely normal.",
        SHORT_SIX.replace("fell", "fe\u01c1"),
        "Full vveight gain occurred later.",
        "Note: Xyzab cdefgh ijklm uv. More context.",
    ]

    for i, val in enumerate(refused_variants):
        out = check_entry(
            _make_entry(tmp_path / f"r7_bad_{i}", status, lambda d, v=val: d["claims"]["claims"][0].__setitem__("notes", v)),
            text_file,
        )
        assert out["result"] == "refused", f"variant {i} passed: {val!r}"
        assert [e["kind"] for e in out["errors"]] == ["QUOTE"]

    # m03: Hangul filler U+3164 inside word is refused by reproduces_paper_sentence directly (and by FORMAT in check_entry)
    idx = paper_sentence_index(extra_text)
    assert reproduces_paper_sentence(SHORT_EIGHT.replace("treatment", "treat\u3164ment"), idx)
    out_u3164 = check_entry(
        _make_entry(
            tmp_path / "r7_u3164",
            status,
            lambda d: d["claims"]["claims"][0].__setitem__("notes", SHORT_EIGHT.replace("treatment", "treat\u3164ment")),
        ),
        text_file,
    )
    assert out_u3164["result"] == "refused"

    # Boundary check (F17): 4-token initials shorter than 12 skeleton chars pass honestly
    out_short_init = check_entry(
        _make_entry(
            tmp_path / "r7_short_init",
            status,
            lambda d: d["claims"]["claims"][0].__setitem__("notes", "a-b-c-d"),
        ),
        text_file,
    )
    assert out_short_init["result"] == "passed", out_short_init["errors"]

    # Boundary check (k10 / F19d): <18-char sentence glued at both ends inside longer prose does not match mid-word
    out_midword_13 = check_entry(
        _make_entry(
            tmp_path / "r7_midword_13",
            status,
            lambda d: d["claims"]["claims"][0].__setitem__("notes", "Note that xab cd ef gh ij klmx appeared."),
        ),
        text_file,
    )
    assert out_midword_13["result"] == "passed", out_midword_13["errors"]


def test_r7_structural_labels_caption_cap_nine_word_lookalikes_stats_keys_and_split_brackets(tmp_path: Path) -> None:
    caption_short = "Figure 2. Wound healing timeline in treated mice."  # 8 tokens -> allowed title
    caption_long = "Figure 3. Wound healing timeline in treated mice across seven daily cohorts."  # 12 tokens -> cap > 8
    extra_text = (
        PAPER_TEXT
        + f"\n[Figure 2]\n{caption_short} Additional caption details follow here.\n"
        + f"\n[Figure 3]\n{caption_long} More details follow here.\n"
        + "\nFigure S1. Overview of tissue staining (panels A-C, right; n = 4). Results matched controls.\n"
        + "\nSee Fig. 3, A to C for survival curves. Note SI Appendix, Fig. S1 and Table S1.\n"
        + "\nBlot quantification across groups (lanes 1-4; n = 4).\n"
        + "\nStandalone body sentence ends period.\n"
        + "\nTable1\tBody row without period today\n"
        + "\nNine word standalone block without any trailing period here\n"
        + "\n## Unique heading text only\n\nUnique heading text only. Body follows.\n"
    )
    text_file = tmp_path / "paper.txt"
    text_file.write_text(extra_text, encoding="utf-8")

    # F3b: honest figure_or_table & experiment locators with parentheticals / abbreviations pass
    def edit_honest_locators(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][0]["locator"]["figure_or_table"] = "Fig. 3, A to C"
        docs["claims"]["claims"][0]["locator"]["section"] = STRUCTURAL_HEADING
        docs["claims"]["claims"][1]["locator"]["section"] = "Wound healing timeline in treated mice"  # 6w caption title
        docs["claims"]["claims"][1]["locator"]["figure_or_table"] = "Overview of tissue staining (panels A-C, right"
        docs["claims"]["claims"][2]["locator"]["section"] = "SI Appendix, Fig. S1 and Table S1"
        docs["experiments"]["experiments"][0]["datasets"] = [{
            "dataset_id": "GSE000001",
            "use": "reused",
            "described_as": "fixture cohort dataset",
            "source_kind": "repository",
            "locatable": True,
            "repository": "lanes 1-4; n = 4)",
        }]

    out_honest = check_entry(_make_entry(tmp_path / "honest_loc", "free_to_read_no_reuse", edit_honest_locators), text_file)
    assert out_honest["result"] == "passed", out_honest["errors"]

    # F11 (t01, t02, t03) + F22 (probe 25): >8w caption title or 14w excerpt with I/Greek/glued punctuation in locator.section refused
    w16 = SPLIT_SIXTEEN[:-1].split()
    nine_from_16 = " ".join(w16[:9])
    for name, val in [
        ("long_caption_title", "Wound healing timeline in treated mice across seven daily cohorts"),
        ("long_caption_glued", "Wound healing timeline in treated mice across seven,daily cohorts"),
        ("label_9w_greek_I", nine_from_16.replace("Patients", "Pat\u2160ents").replace("in", "\u0399n").replace("expression", "expression,")),
        ("label_tab_prefix", f"Results\t{SHORT_EIGHT}"),
        ("label_period_prefix", f"{STRUCTURAL_HEADING}. {SHORT_EIGHT}"),
        ("label_standalone_period", "Standalone body sentence ends period."),
    ]:
        out_bad_lbl = check_entry(
            _make_entry(
                tmp_path / f"bad_lbl_{name}",
                "free_to_read_no_reuse",
                lambda d, v=val: d["claims"]["claims"][0]["locator"].__setitem__("section", v),
            ),
            text_file,
        )
        assert out_bad_lbl["result"] == "refused", f"{name} passed in locator.section"

    # t01, t02, t04, t05: heading exemption (t04) and short non-period exclusions (t01, t02, t05)
    r7_idx = paper_sentence_index(extra_text)
    assert not reproduces_paper_sentence("Unique heading text only", r7_idx, structural_label=True)
    assert reproduces_paper_sentence("Table1\tBody row without period today", r7_idx, structural_label=True)
    assert reproduces_paper_sentence(
        "Nine word standalone block without any trailing period here", r7_idx, structural_label=True
    )

    # p02, p03: structural-label exemption does NOT extend to non-structural notes or discrepancy statements[*].quote
    out_p02 = check_entry(
        _make_entry(
            tmp_path / "p02_notes",
            "free_to_read_no_reuse",
            lambda d: d["claims"]["claims"][0].__setitem__("notes", "Wound healing timeline in treated mice"),
        ),
        text_file,
    )
    assert out_p02["result"] == "refused"

    def edit_p02_quote(docs: dict[str, Any]) -> None:
        _add_discrepancy(docs, _paper_statement(), _fig_statement(STRUCTURAL_HEADING, figure_or_table="Figure 1"))

    out_p02_quote = check_entry(
        _make_entry(tmp_path / "p02_stmt_quote", "free_to_read_no_reuse", edit_p02_quote),
        text_file,
    )
    assert out_p02_quote["result"] == "refused"

    out_p03 = check_entry(
        _make_entry(
            tmp_path / "p03_desc",
            "free_to_read_no_reuse",
            lambda d: d["experiments"]["experiments"][0].__setitem__("described_as", STRUCTURAL_HEADING),
        ),
        text_file,
    )
    assert out_p03["result"] == "refused"

    # F4b: 15w split 8+7 across two notes with glued comma refused
    def edit_f4b(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][0]["notes"] = " ".join(w16[:8]) + ",note"
        docs["claims"]["claims"][1]["notes"] = " ".join(w16[8:])

    out_f4b = check_entry(_make_entry(tmp_path / "f4b_split", "free_to_read_no_reuse", edit_f4b), text_file)
    assert out_f4b["result"] == "refused"

    # F12 (q02-q04, q07): reported_stats top-level & nested keys and citations keys are redacted as <key N>
    out_stats_key = check_entry(
        _make_entry(
            tmp_path / "stats_key",
            "free_to_read_no_reuse",
            lambda d: d["claims"]["claims"][0].__setitem__("reported_stats", {"safe": {SHORT_SIX: 1}}),
        ),
        text_file,
    )
    assert out_stats_key["result"] == "refused"
    msg = out_stats_key["errors"][0]["message"]
    assert "reported_stats.<key 1>.<key 1>" in msg
    assert "safe" not in msg
    assert "FAKE_GENE_7" not in msg

    # q04: dict inside a list under reported_stats also redacts keys as <key N>
    out_stats_list_key = check_entry(
        _make_entry(
            tmp_path / "stats_list_key",
            "free_to_read_no_reuse",
            lambda d: d["claims"]["claims"][0].__setitem__("reported_stats", {"items": [{SHORT_SIX: 1}]}),
        ),
        text_file,
    )
    assert out_stats_list_key["result"] == "refused"
    list_msg = out_stats_list_key["errors"][0]["message"]
    assert "reported_stats.<key 1>[0].<key 1>" in list_msg
    assert "items" not in list_msg
    assert "FAKE_GENE_7" not in list_msg

    # F12 (q02-q04): citations[0] dict keys are redacted as <key N> in _copied_text_problems too
    cit_entry_dir = _make_entry(tmp_path / "cit_key", "free_to_read_no_reuse")
    cit_docs = {
        name: yaml.safe_load((cit_entry_dir / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims")
    }
    cit_docs["claims"]["citations"] = [{SHORT_EIGHT: "note"}]
    cit_probs = _copied_text_problems(cit_docs, extra_text)
    assert any("citations[0].<key 1>" in p and "FAKE_GENE_8" not in p for p in cit_probs), cit_probs


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
def test_abbrev_unmatched_brackets_short_index_tag_glue_and_multiletter_confusables(
    tmp_path: Path, status: str
) -> None:
    etc_prev = "Fixture panels covered donors, sites, seasons, etc."
    etc_follow = "Treated fixture pups lost weight within days."
    etal_prev = "This fixture pattern was first described by Doe et al."
    etal_follow = "Fixture cells from line Z failed to divide."
    list_sent = "Groups were 1) treated or 2) untreated."
    paren_open = "Fixture values rose (range 2-5 in all groups."
    paren_follow = "Fixture cells shrank after stress."
    paren_long = "Fixture mice slept longer at night after treatment with the fixture drug."
    bracket_open = "Fixture ratios were stable [see the fixture table for each site."
    bracket_follow = "Fixture pups grew normally until weaning."
    short_six = "We saw it in two mice."
    oo_sent = "Fixture mice lost weight too soon after flooding."
    ts_sent = "Fixture rats lost fat in their first two weeks."
    aa_sent = "Fixture bazaar donors gave blood samples every week."
    long_17 = "Fixture donors from the northern cohort showed much slower wound closure than donors from the southern cohort."

    extra_text = (
        PAPER_TEXT
        + f"\n{etc_prev} {etc_follow}\n\n{etal_prev} {etal_follow}\n"
        + f"\n{list_sent}\n\n{paren_open} {paren_follow} {paren_long}\n"
        + f"\n{bracket_open} {bracket_follow}\n"
        + f"\n{short_six}\n{oo_sent}\n{ts_sent}\n{aa_sent}\n{long_17}\n"
        + "\nA B C D.\nA B C D E F.\nab cd ef gh ij klm.\naa bb cc dd.\n"
        + "\n[Figure 4]\nFigure 4. Wound healing timeline in treated mice across seven cohorts. More details here.\n"
    )
    text_file = tmp_path / "paper.txt"
    text_file.write_text(extra_text, encoding="utf-8")

    # Sentences before/after sentence-ending abbreviations, with/after unmatched brackets,
    # short-skeleton sentences glued to Fig2, and multi-letter UTS #39 confusables are refused.
    refused_cases = [
        ("etc_prev", etc_prev),
        ("etc_follow", etc_follow),
        ("etc_follow_hyphen", "-".join(etc_follow[:-1].split()) + "."),
        ("etal_follow", etal_follow),
        ("list_parens", list_sent),
        ("after_open_paren", paren_follow),
        ("after_open_paren_hyphen", "-".join(paren_long[:-1].split()) + "."),
        ("after_open_bracket", bracket_follow),
        ("short_fig2_lead", "Fig2" + short_six),
        ("short_fig2_trail", short_six[:-1] + "Fig2."),
        ("short_fig2_prose", "See Fig2" + short_six + " As expected."),
        ("conf_oo", oo_sent.replace("too", "t\ua74f", 1)),
        ("conf_ts", ts_sent.replace("rats", "ra\u02a6", 1)),
        ("conf_aa", aa_sent.replace("bazaar", "baz\ua733r", 1)),
        ("conf_cyr_oo", oo_sent.replace("soon", "s\ua699n")),
        ("short_index_hyphen", "See A-B C D E F now."),
        ("floor_13_nospace", "abcdefghijklm."),
        ("piece_bounds_gate", "Note: A-B-C-D."),
        ("nine_word_notes_lookalike", " ".join(long_17.split()[:9]).replace("cohort", "c0hort")),
    ]
    for name, val in refused_cases:
        out_note = check_entry(
            _make_entry(tmp_path / f"n_{name}", status, lambda d, v=val: d["claims"]["claims"][0].__setitem__("notes", v)),
            text_file,
        )
        assert out_note["result"] == "refused", f"{name} passed in notes"
        out_sec = check_entry(
            _make_entry(tmp_path / f"s_{name}", status, lambda d, v=val: d["claims"]["claims"][0]["locator"].__setitem__("section", v)),
            text_file,
        )
        assert out_sec["result"] == "refused", f"{name} passed in locator.section"

    # Multi-letter confusables also fail in discrepancy quotes and fold_lookalikes
    assert fold_lookalikes("\ua74f\u02a6\ua733\u00e6\u0153\ua735") == "ootsaaaeoeao"
    out_q = check_entry(
        _make_entry(
            tmp_path / "q_oo",
            status,
            lambda d: _add_discrepancy(d, _paper_statement(), _fig_statement(oo_sent.replace("too", "t\ua74f", 1))),
        ),
        text_file,
    )
    assert out_q["result"] == "refused"

    # Label excerpts (>=9 words) with replaced/removed spaces are refused in locator.section & experiments[*].locator
    ex12 = long_17.split()[2:14]
    for ename, eval_str in [
        ("hyphens", "-".join(ex12)),
        ("underscores", "_".join(ex12)),
        ("nospaces", "".join(ex12)),
        ("alt_hyphens", " ".join("-".join(ex12[i : i + 2]) for i in range(0, 12, 2))),
        ("nine_word_caption_hyphen", "Wound-healing-timeline-in-treated-mice-across-seven-cohorts"),
    ]:
        out_l1 = check_entry(
            _make_entry(tmp_path / f"l1_{ename}", status, lambda d, v=eval_str: d["claims"]["claims"][0]["locator"].__setitem__("section", v)),
            text_file,
        )
        assert out_l1["result"] == "refused", f"{ename} passed in locator.section"
        out_l2 = check_entry(
            _make_entry(tmp_path / f"l2_{ename}", status, lambda d, v=eval_str: d["experiments"]["experiments"][0].__setitem__("locator", v)),
            text_file,
        )
        assert out_l2["result"] == "refused", f"{ename} passed in experiments[0].locator"

    # Honest short-index end boundary (u04), 12-char floor below threshold (e02), and 9-word caption cap (a05/a06)
    idx = paper_sentence_index(extra_text)
    assert not reproduces_paper_sentence("See A-B C D E Fx.", idx)
    assert not reproduces_paper_sentence("aabbccdd", idx)
    assert reproduces_paper_sentence(
        "Wound healing timeline in treated mice across seven cohorts", idx, structural_label=True
    )


def test_eight_word_glued_anchors_and_linear_pipe_handling(tmp_path: Path) -> None:
    glued_cases = [
        ("Fixture thymi from mutant pups held fewer FAKE_GENE_40+FAKE_GENE_41+ cells than controls at birth.",
         "held fewer FAKE_GENE_40+FAKE_GENE_41+ cells than controls at birth"),
        ("Fixture wound closure was slower in treated donors with p<0.05 across all sites.",
         "slower in treated donors with p<0.05 across all"),
        ("Fixture reporters carrying the FAKE_GENE_42 3'UTR were repressed in stressed fixture cells.",
         "reporters carrying the FAKE_GENE_42 3'UTR were repressed in"),
        ("Fixture organoids from line K grew faster with n=6 donors per group.",
         "organoids from line K grew faster with n=6"),
        ("Fixture donors showed FAKE_GENE_43 scores of 4.1\u00b10.3 in every cohort site.",
         "showed FAKE_GENE_43 scores of 4.1\u00b10.3 in every cohort"),
    ]
    extra_text = PAPER_TEXT + "\n" + "\n".join(s for s, _ in glued_cases) + "\n"
    text_file = tmp_path / "paper.txt"
    text_file.write_text(extra_text, encoding="utf-8")

    for i, (sent, anchor) in enumerate(glued_cases):
        loc = sentence_locator(sent, extra_text)
        assert loc is not None
        out_anc = check_entry(
            _make_entry(
                tmp_path / f"anc_{i}",
                "free_to_read_no_reuse",
                lambda d, sha=loc["sentence_sha256"], a=anchor: d["claims"]["claims"][2]["locator"].update(
                    {"sentence_sha256": sha, "short_anchor": a}
                ),
            ),
            text_file,
        )
        assert out_anc["result"] == "passed", f"glued 8w anchor {i} refused: {out_anc['errors']}"
        out_note = check_entry(
            _make_entry(
                tmp_path / f"note_{i}",
                "free_to_read_no_reuse",
                lambda d, a=anchor: d["claims"]["claims"][0].__setitem__("notes", f"Summary: {a}"),
            ),
            text_file,
        )
        assert out_note["result"] == "passed", f"glued 8w note {i} refused: {out_note['errors']}"

    # 7+ pipes mixing '|' as 'l' and '|' as separator are refused in notes and locator.section
    pipe_core = SHORT_EIGHT.replace("fell", "fel|").replace("markedly after", "marked|y|after")
    assert pipe_core != SHORT_EIGHT
    for pname, pval in [
        ("prefix_7_pipes", "A|B|C|D|E|F|G: " + pipe_core),
        ("suffix_8_pipes", pipe_core + " ||||||"),
        ("many_pipes", "A|B|C|D|E|F|G|H|I|J|K|L: " + SHORT_EIGHT.replace("fell", "fe||").replace("after fixture", "after|fixture")),
    ]:
        out_pn = check_entry(
            _make_entry(tmp_path / f"pn_{pname}", "free_to_read_no_reuse", lambda d, v=pval: d["claims"]["claims"][0].__setitem__("notes", v)),
            text_file,
        )
        assert out_pn["result"] == "refused", f"{pname} passed in notes"
        out_ps = check_entry(
            _make_entry(tmp_path / f"ps_{pname}", "free_to_read_no_reuse", lambda d, v=pval: d["claims"]["claims"][0]["locator"].__setitem__("section", v)),
            text_file,
        )
        assert out_ps["result"] == "refused", f"{pname} passed in locator.section"

    # Relative scaling: 1,990-char field with 6 or 30 pipes stays well under 10x spaced field cost
    idx = paper_sentence_index(extra_text)
    words = ("fixture donor panel site batch week cohort sample " * 60).split()
    plain = " ".join(words)[:1990]
    cut6 = {len(plain) * k // 7 for k in range(1, 7)}
    cut30 = {len(plain) * k // 31 for k in range(1, 31)}
    piped6 = "".join("|" if i in cut6 else ch for i, ch in enumerate(plain))
    piped30 = "".join("|" if i in cut30 else ch for i, ch in enumerate(plain))
    spaced = piped6.replace("|", " ")

    def best_sec(val: str) -> float:
        best = float("inf")
        for _ in range(3):
            t0 = time.perf_counter()
            assert not reproduces_paper_sentence(val, idx)
            best = min(best, time.perf_counter() - t0)
        return best

    t_spaced = best_sec(spaced)
    assert best_sec(piped6) < max(t_spaced * 10.0, 0.005)
    assert best_sec(piped30) < max(t_spaced * 10.0, 0.005)


def test_open_question_claim_uses_same_nonreuse_copy_checks(tmp_path: Path) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")

    def make_oq(docs: dict[str, Any], *, notes: str, section: str) -> None:
        loc = sentence_locator(SENTENCES["K152.c01"], PAPER_TEXT)
        assert loc is not None
        base_claim = docs["claims"]["claims"][0]
        docs["claims"]["claims"].append({
            "claim_id": "K152.oq1",
            "subject": {"kind": "gene", "id": "ENSG00000141510", "label": "TP53"},
            "predicate": "increases",
            "object": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
            "direction": "not_stated",
            "context_id": base_claim["context_id"],
            "claim_type": "open_question",
            "asserted_strength": "causal",
            "author_certainty": "speculated",
            "backed_by": list(base_claim["backed_by"]),
            "rests_on": "text",
            "locator": {"section": section, **loc},
            "notes": notes,
        })

    out_ok = check_entry(
        _make_entry(tmp_path / "oq_ok", "free_to_read_no_reuse", lambda d: make_oq(d, notes="Paraphrased open question.", section="Discussion")),
        text_file,
    )
    assert out_ok["result"] == "passed", out_ok["errors"]

    out_bad_notes = check_entry(
        _make_entry(tmp_path / "oq_bad_n", "free_to_read_no_reuse", lambda d: make_oq(d, notes=SHORT_EIGHT, section="Discussion")),
        text_file,
    )
    assert out_bad_notes["result"] == "refused" and "claims[5].notes" in out_bad_notes["errors"][0]["message"]

    out_bad_sec = check_entry(
        _make_entry(tmp_path / "oq_bad_s", "free_to_read_no_reuse", lambda d: make_oq(d, notes="Paraphrased open question.", section="-".join(SHORT_EIGHT[:-1].split()))),
        text_file,
    )
    assert out_bad_sec["result"] == "refused" and "claims[5].locator.section" in out_bad_sec["errors"][0]["message"]


def test_label_hyphenated_digraph_piped_space_bounds_and_pipe_cl_collapse(tmp_path: Path) -> None:
    # B1: hyphenated digraphs ('C-index') in paper_label_skeleton_index match _skeleton_parts_and_bounds
    v04_paper = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.4" / "paper.txt"
    v04_text = v04_paper.read_text(encoding="utf-8")
    v04_entry = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.4" / "papers" / "PMC0000" / "PMC0000004"
    b1_dir = tmp_path / "pmc4_nonreuse"
    shutil.copytree(v04_entry, b1_dir)
    pdoc = yaml.safe_load((b1_dir / "paper.yaml").read_text(encoding="utf-8"))
    pdoc.update(access_status="free_to_read_no_reuse", license="CC-BY-NC-4.0")
    (b1_dir / "paper.yaml").write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
    edoc = yaml.safe_load((b1_dir / "experiments.yaml").read_text(encoding="utf-8"))
    for model in edoc.get("models") or []:
        for disease in model.get("models_disease") or []:
            quote = disease.pop("quote", None)
            if quote:
                loc = sentence_locator(quote, v04_text)
                assert loc is not None
                disease.update(loc)
    (b1_dir / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    cdoc = yaml.safe_load((b1_dir / "claims.yaml").read_text(encoding="utf-8"))
    for claim in cdoc["claims"]:
        quote = claim["locator"].pop("quote", None)
        if quote:
            loc = sentence_locator(quote, v04_text)
            assert loc is not None
            claim["locator"].update(loc)
        claim.pop("notes", None)
    (b1_dir / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    out_b1_ok = check_entry(b1_dir, v04_paper)
    assert out_b1_ok["result"] == "passed", out_b1_ok["errors"]
    cdoc["claims"][-1]["locator"]["section"] = "Fixture-deep-model-D-improved-C-index-(0.79-vs-0.74,-P"
    (b1_dir / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    out_b1 = check_entry(b1_dir, v04_paper)
    assert out_b1["result"] == "refused" and any("locator.section" in e["message"] for e in out_b1["errors"])

    # B2 & B3: short sentences starting/ending with space-separated 'L' alongside '|', plus 'c|' -> 'cl' -> 'd'
    extra_text = (
        PAPER_TEXT
        + "\nA B C D E L.\nL A B C D E.\n"
        + "Fixture cells showed close wound closure across all cohorts.\n"
        + "Fixture donors from northern sites showed close wound closure and faster healing than southern control cohorts.\n"
    )
    text_file = tmp_path / "paper.txt"
    text_file.write_text(extra_text, encoding="utf-8")

    b2_cases = [
        "See A B C D E |.",
        "See A B C D E | now.",
        "A|B: See A-B-C-D-E L now.",
        "See | A B C D E now.",
        "A|B: See L A-B-C-D-E now.",
    ]
    for i, val in enumerate(b2_cases):
        out_n = check_entry(
            _make_entry(tmp_path / f"b2_n_{i}", "free_to_read_no_reuse", lambda d, v=val: d["claims"]["claims"][0].__setitem__("notes", v)),
            text_file,
        )
        assert out_n["result"] == "refused", f"B2 notes passed: {val!r}"
        out_s = check_entry(
            _make_entry(tmp_path / f"b2_s_{i}", "free_to_read_no_reuse", lambda d, v=val: d["claims"]["claims"][0]["locator"].__setitem__("section", v)),
            text_file,
        )
        assert out_s["result"] == "refused", f"B2 section passed: {val!r}"

    # Negative boundary controls: glued lowercase 'x' around spaced 'L' / '|' must still pass
    for i, safe_val in enumerate(["See A B C D E lx.", "See xl A B C D E.", "See A B C D E |x."]):
        out_safe = check_entry(
            _make_entry(tmp_path / f"b2_ok_{i}", "free_to_read_no_reuse", lambda d, v=safe_val: d["claims"]["claims"][0].__setitem__("notes", v)),
            text_file,
        )
        assert out_safe["result"] == "passed", f"B2 safe boundary refused: {safe_val!r} -> {out_safe['errors']}"

    # B3: 'c|' -> 'cl' -> 'd' in contained hyphenated prose and label excerpts
    out_b3_notes = check_entry(
        _make_entry(
            tmp_path / "b3_notes",
            "free_to_read_no_reuse",
            lambda d: d["claims"]["claims"][0].__setitem__("notes", "See fixture-cells-showed-c|ose-wound-c|osure-across-all-cohorts."),
        ),
        text_file,
    )
    assert out_b3_notes["result"] == "refused"
    out_b3_sec = check_entry(
        _make_entry(
            tmp_path / "b3_sec",
            "free_to_read_no_reuse",
            lambda d: d["claims"]["claims"][0]["locator"].__setitem__("section", "northern-sites-showed-c|ose-wound-c|osure-and-faster-healing"),
        ),
        text_file,
    )
    assert out_b3_sec["result"] == "refused"


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
def test_kan289_fold_boundaries_pipes_abbrevs_brackets_uts39_short_glue_and_free_excerpts(
    tmp_path: Path, status: str
) -> None:
    rn_sent = "Fixture mice kept for nine weeks showed lower weight."
    ci_sent = "Fixture donors showed a specific increase in plasma."
    cl_sent = "Fixture rats were basic lean animals after weaning."
    vv_sent = "Fixture cells moved very vibrantly in culture dishes."
    clear_sent = "Fixture mice showed a clear drop in weight after fixture treatment."
    d11_sent = "Fixture pups showed reduced growth at weaning in every litter."
    etc_prev = "Fixture panels covered donors, sites, seasons, etc."
    mrna_next = "mRNA levels fell in fixture cells after stress."
    etal_prev = "This fixture pattern was first described by Doe et al."
    sirna_next = "siRNA knockdown slowed fixture wound closure."
    greek_next = "\u03b2-catenin levels rose in fixture organoids."
    paren_open = "Fixture values rose sharply (fixture cells shrank after stress."
    paren_close = "Fixture mice slept longer at night.)"
    after_paren = "Fixture wounds closed fully by day nine."
    uts_bl = "Fixture donors gave blood samples every second week."
    uts_lo = "Fixture wounds slowed sharply after the fixture drug."
    uts_rn = "Fixture pups were warm at night after feeding."
    uts_oo = "Fixture donors took two doses every morning."
    short_6 = "It is in a big cup."
    short_4 = "Fixture mice slept poorly."
    long_21 = (
        "Fixture donors kept for nine weeks in the cold room lost more weight than donors kept in the warm room."
    )
    honest_paren = "We measured no effect (p < 0.05.) in fixture cells."

    extra_text = (
        PAPER_TEXT
        + "\n"
        + "\n".join([rn_sent, ci_sent, cl_sent, vv_sent, clear_sent, d11_sent])
        + f"\n\n{etc_prev} {mrna_next}\n\n{etal_prev} {sirna_next}\n\n{etal_prev} {greek_next}\n"
        + f"\n{paren_open} {paren_close} {after_paren}\n"
        + "\n"
        + "\n".join([uts_bl, uts_lo, uts_rn, uts_oo, short_6, short_4, long_21, honest_paren])
        + "\n"
    )
    text_file = tmp_path / "paper.txt"
    text_file.write_text(extra_text, encoding="utf-8")

    excerpt12 = " ".join(long_21.split()[4:16])
    excerpt12_rn = " ".join(long_21.split()[1:13]).replace("for nine", "fornine")

    refused_cases = [
        # F29: space removed at r+n, c+i, c+l, v+v fold boundaries (sentences, hyphenated, and label excerpts)
        ("f29_rn", rn_sent.replace("for nine", "fornine")),
        ("f29_ci", ci_sent.replace("specific increase", "specificincrease")),
        ("f29_cl", cl_sent.replace("basic lean", "basiclean")),
        ("f29_vv", vv_sent.replace("very vibrantly", "veryvibrantly")),
        ("f29_long_hyphen_rn", "-".join(long_21.replace("for nine", "fornine").split())),
        ("f29_excerpt_rn", excerpt12_rn),
        # F30: c| for cl or d together with a glue pipe between letters
        ("f30_clear_glue", clear_sent.replace("clear", "c|ear").replace("weight after", "weight|after")),
        ("f30_d11_glue", d11_sent.replace("reduced", "reducec|").replace("pups showed", "pups|showed")),
        # F25b: sentences after etc. / et al. starting lowercase, Greek, or bracket
        ("f25b_mrna", mrna_next),
        ("f25b_etc_prev", etc_prev),
        ("f25b_sirna", sirna_next),
        ("f25b_greek", greek_next),
        # F26b: sentences inside a matched bracket pair spanning a sentence end, and after .)
        ("f26b_inside", "Fixture mice slept longer at night."),
        ("f26b_open", "Fixture values rose sharply (fixture cells shrank after stress)."),
        ("f26b_after_paren", after_paren),
        # F27b: UTS #39 pure and marked look-alikes
        ("f27b_bl", uts_bl.replace("blood", "\u042bood")),
        ("f27b_lo", uts_lo.replace("slowed", "s\u042ewed")),
        ("f27b_rn", uts_rn.replace("warm", "war\u0560")),
        ("f27b_oo", uts_oo.replace("doses", "d\u04e9ses")),
        ("f27b_theta", uts_oo.replace("doses", "d\u03b8ses")),
        # F19c: short sentence (<18 skeleton chars) glued with no case/digit change, plus 4-word glued
        ("f19c_6w_trail", short_6[:-1] + "too."),
        ("f19c_6w_lead_lower", "see" + short_6.lower()),
        ("f19c_6w_lead_upper", "FIG" + short_6.upper()),
        ("f19c_4w_fig2", "Fig2" + short_4),
        ("f19c_4w_trail", short_4[:-1] + "too."),
        # F32: 12-word excerpt with hyphens, underscores, or spaces removed in free text
        ("f32_hyphens", "-".join(excerpt12.split())),
        ("f32_underscores", "_".join(excerpt12.split())),
        ("f32_nospaces", "".join(excerpt12.split())),
        ("f32_prose_hyphens", "Summary: " + "-".join(excerpt12.split()) + " in donors."),
    ]
    for name, val in refused_cases:
        out_n = check_entry(
            _make_entry(tmp_path / f"k289_n_{name}", status, lambda d, v=val: d["claims"]["claims"][0].__setitem__("notes", v)),
            text_file,
        )
        assert out_n["result"] == "refused", f"{name} passed in notes: {val!r}"
        assert [e["kind"] for e in out_n["errors"]] == ["QUOTE"]

        out_q = check_entry(
            _make_entry(
                tmp_path / f"k289_q_{name}",
                status,
                lambda d, v=val: _add_discrepancy(d, _paper_statement(), _fig_statement(v)),
            ),
            text_file,
        )
        assert out_q["result"] == "refused", f"{name} passed in figure quote: {val!r}"
        assert [e["kind"] for e in out_q["errors"]] == ["QUOTE"]

        out_s = check_entry(
            _make_entry(
                tmp_path / f"k289_s_{name}",
                status,
                lambda d, v=val: d["claims"]["claims"][0]["locator"].__setitem__("section", v),
            ),
            text_file,
        )
        assert out_s["result"] == "refused", f"{name} passed in locator.section: {val!r}"
        assert [e["kind"] for e in out_s["errors"]] == ["QUOTE"]

    # Negative / honest controls: 8-word excerpt, lowercase after .), and mid-word substring stay allowed
    excerpt8 = "-".join(long_21.split()[4:12])
    for ok_name, ok_val in [
        ("excerpt8_hyphens", excerpt8),
        ("after_paren_lower", "in fixture cells."),
    ]:
        out_ok = check_entry(
            _make_entry(
                tmp_path / f"k289_ok_{ok_name}",
                status,
                lambda d, v=ok_val: d["claims"]["claims"][0].__setitem__("notes", v),
            ),
            text_file,
        )
        assert out_ok["result"] == "passed", f"{ok_name} falsely refused: {out_ok['errors']}"

    # F31: linear scaling in _record_tag_bounds / reproduces_paper_sentence on glued case/digit runs
    idx = paper_sentence_index(extra_text)

    def best_sec(val: str) -> float:
        best = float("inf")
        for _ in range(3):
            t0 = time.perf_counter()
            assert not reproduces_paper_sentence(val, idx)
            best = min(best, time.perf_counter() - t0)
        return best

    t_short = best_sec("a1" * 500)
    t_long = best_sec("a1" * 2000)
    assert t_long < max(t_short * 7.0, 0.02)


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
def test_kan289_r2_short_glue_free_bounds_closers_uts39_citations_and_positive_controls(
    tmp_path: Path, status: str
) -> None:
    assert not hasattr(PaperLabelSkeletonIndex, "exact_skels_by_prefix")
    assert fold_lookalikes("\u028b\ua4e6\ua728\u01eb\u0493\ua761") == "uvT3orw"

    s6 = "It is in a big cup."
    s5 = "The cat sat on mats."
    s4 = "Fixture mice slept poorly."
    s4_tiny = "A B C D E F."
    long_free = "Fixture donors kept for eleven weeks in the dark room lost more fat than donors kept in the bright room."
    short_9w = "It sat in a big cup on a mat by the wall yesterday."
    tiny_9w = "We saw a 1 b 2 c 3 d 4 e f g."
    cjk_sent = "Fixture donors kept for six days in the \u4e2d room lost more salt than donors kept in the dry room today."

    paren_open = "Fixture values rose sharply (fixture cells shrank after stress."
    paren_close = "Fixture mice slept longer at night.)"
    q_open = 'Fixture keepers wrote "sample cells shrank after stress.'
    q_close = 'Sample mice slept longer at night."'
    br_open = "Fixture keepers noted [sample cells shrank after stress."
    br_close = "Sample mice slept longer at night.]"
    sq_open = "Fixture keepers wrote 'sample cells shrank after stress."
    sq_close = "Sample mice slept longer at night.'"

    closer_next = {
        "mRNA": "mRNA levels fell in fixture livers after stress.",
        "p53": "p53 levels rose in fixture livers after stress.",
        "digit": "12 fixture donors gave blood in winter.",
        "beta": "\u03b2-catenin rose in fixture livers after stress.",
    }

    uts_u = "Fixture donors used large cups during the summer trials."
    uts_v = "Fixture donors visited every clinic during the summer trials."
    uts_t3 = "Fixture donors had T3 levels measured in serum samples."
    uts_w = "Fixture mice gained weight rapidly after fixture feeding."
    uts_n = "Fixture pups showed normal growth during weaning trials."

    cite_prevs = [
        ("num", "Fixture hearts beat faster in the warm room.12"),
        ("list", "Fixture hearts beat faster in the warm room.12,13"),
        ("bracket", "Fixture hearts beat faster in the warm room.[3]"),
        ("paren", "Fixture hearts beat faster in the warm room.(4)"),
        ("super", "Fixture hearts beat faster in the warm room.\u00b9\u00b2"),
        ("dagger", "Fixture hearts beat faster in the warm room.\u2020"),
        ("star", "Fixture hearts beat faster in the warm room.*"),
        ("guillemet", "Fixture keepers called it the \u00abwarm phase.\u00bb"),
    ]
    cite_sents: dict[str, str] = {}
    cite_paras: list[str] = []
    for i, (ck, prev) in enumerate(cite_prevs):
        sent = (
            f"mRNA{i}x levels fell slowly during cold nights."
            if ck == "num"
            else f"Sample{i}x lungs filled slowly during cold nights."
        )
        cite_sents[ck] = sent
        cite_paras.append(f"{prev} {sent}")
    cite_between_sent = "Sample8x lungs filled slowly during cold nights."
    cite_paras.append(f"Fixture hearts beat faster in the warm room.90 {cite_between_sent}13 Next sentence follows.")

    kept_abbrev_prevs = [
        ("st", "Fixture donors came from the clinic on Main St."),
        ("no", "The fixture result held for the cohort No."),
        ("vs", "The fixture result held for treated vs."),
    ]
    kept_abbrev_sents: dict[str, str] = {}
    kept_abbrev_paras: list[str] = []
    for i, (ak, prev) in enumerate(kept_abbrev_prevs):
        sent = f"Cohort{i}x lungs filled slowly during cold nights."
        kept_abbrev_sents[ak] = sent
        kept_abbrev_paras.append(f"{prev} {sent}")

    honest_eg_paren = "See (e.g.) mice in four treated cohorts."
    honest_decimal = "The value was 0.05 in four treated cohorts."
    honest_paren_3w = "We measured no effect (p < 0.05.) in fixture cells."
    honest_abbrevs = (
        "Fixture clinics included St. Jude Children's Research Hospital and cohort No. 12 in the study "
        "comparing treated vs. control mice today, see SI Appendix, Fig. S1 and Table S1."
    )
    f35_honest_sent = "Fixture wild type donors matched wild-type controls across all eight cohorts."

    closer_paras = []
    for k, s in closer_next.items():
        closer_paras.extend([
            f"{paren_open} {paren_close} {s}",
            f"{q_open} {q_close} {s.replace('fixture', 'sample')}",
            f"{br_open} {br_close} {s.replace('fixture', 'cohort')}",
            f"{sq_open} {sq_close} {s.replace('fixture', 'donor')}",
        ])

    extra_text = (
        PAPER_TEXT
        + "\n"
        + "\n".join([
            s6, s5, s4, s4_tiny, long_free, short_9w, tiny_9w, cjk_sent,
            uts_u, uts_v, uts_t3, uts_w, uts_n,
            honest_eg_paren, honest_decimal, honest_paren_3w, honest_abbrevs, f35_honest_sent,
        ])
        + "\n\n"
        + "\n\n".join(closer_paras + cite_paras + kept_abbrev_paras)
        + "\n"
    )
    text_file = tmp_path / "paper.txt"
    text_file.write_text(extra_text, encoding="utf-8")

    ex12 = long_free.split()[2:14]
    cjk_ex15 = cjk_sent.split()[1:16]

    refused_cases = [
        # F19d: short sentences (>=12 skeleton chars) glued at both ends (standalone, clause-split, and 1-end in prose)
        ("f19d_s6_nospace", "xy" + s6.lower()[:-1].replace(" ", "") + "zz"),
        ("f19d_s6_spaced", "xy" + s6.lower()[:-1] + "zz"),
        ("f19d_s6_clause", "Summary: xy" + s6.lower()[:-1] + "zz."),
        ("f19d_s6_prose_lead", "Note that xy" + s6.lower()[:-1] + " appeared."),
        ("f19d_s6_prose_trail", "Note that " + s6.lower()[:-1] + "zz appeared."),
        ("f19d_s6_prose_piped_trail", "Note that " + s6.lower()[:-1].replace(" ", "|") + "zz appeared."),
        ("f19d_s6_piped", "xy" + s6.lower()[:-1].replace("i", "|") + "zz"),
        ("f19d_s5_spaced", "ab" + s5.lower()[:-1] + "cd"),
        ("f19d_s5_nospace", "ab" + s5.lower()[:-1].replace(" ", "") + "cd"),
        ("f19d_s4_spaced", "xy" + s4.lower()[:-1] + "zz"),
        ("f19d_s4_fig2_prose", "See Fig2" + s4),
        # F32b: 12-word excerpt (>=32 skeleton chars) with no spaces glued at both ends
        ("f32b_nospace", "xq" + "".join(ex12) + "qx"),
        ("f32b_prose", "Overall the" + "".join(ex12) + "was seen."),
        ("f32b_piped", "xq" + "".join(ex12).replace("l", "|") + "qx"),
        # F26c: lowercase/Greek/digit starts after .), .", .], .'
        ("f26c_paren_mrna", closer_next["mRNA"]),
        ("f26c_paren_p53", closer_next["p53"]),
        ("f26c_paren_digit", closer_next["digit"]),
        ("f26c_paren_beta", closer_next["beta"]),
        ("f26c_quote_mrna", closer_next["mRNA"].replace("fixture", "sample")),
        ("f26c_bracket_p53", closer_next["p53"].replace("fixture", "cohort")),
        ("f26c_squote_beta", closer_next["beta"].replace("fixture", "donor")),
        # F27c: 6 aligned UTS #39 confusables + eng (g7)
        ("f27c_u028b", uts_u.replace("used", "\u028bsed")),
        ("f27c_ua4e6", uts_v.replace("visited", "\ua4e6isited")),
        ("f27c_u01eb", uts_u.replace("donors", "d\u01ebnors")),
        ("f27c_u0493", uts_u.replace("large", "la\u0493ge")),
        ("f27c_ua728", uts_t3.replace("T3", "\ua728")),
        ("f27c_ua761", uts_w.replace("weight", "\ua761eight")),
        ("f27c_u014b", uts_n.replace("normal", "\u014bormal")),
        # F34: 15-word excerpt around empty-skeleton token with hyphens for spaces
        ("f34_cjk_hyphen", "-".join(cjk_ex15)),
        ("f33_between_cites", cite_between_sent),
        *[("f33_" + ck, s) for ck, s in cite_sents.items()],
        *[("f33b_" + ak, s) for ak, s in kept_abbrev_sents.items()],
    ]
    for name, val in refused_cases:
        for field_name, mutator in [
            ("notes", lambda d, v=val: d["claims"]["claims"][0].__setitem__("notes", v)),
            ("quote", lambda d, v=val: _add_discrepancy(d, _paper_statement(), _fig_statement(v))),
            ("section", lambda d, v=val: d["claims"]["claims"][0]["locator"].__setitem__("section", v)),
        ]:
            out = check_entry(_make_entry(tmp_path / f"r2_{name}_{field_name}", status, mutator), text_file)
            assert out["result"] == "refused", f"{name} passed in {field_name}: {val!r}"
            assert [e["kind"] for e in out["errors"]] == ["QUOTE"]

    # Bidirectional positive controls: honest fragments, bounded short windows, F33b abbrevs, decimals, and 8-word anchors pass
    short_9w_sub = " ".join(short_9w.split()[2:11])
    tiny_9w_sub = " ".join(tiny_9w.split()[2:11])
    honest_cjk_anchor = " ".join(cjk_sent.split()[3:11])
    honest_f35_anchor = " ".join(f35_honest_sent.split()[:8])
    positive_notes = [
        ("f19d_below_12_one_end", "See A B C D E Fx."),
        ("f19d_below_12_mid_word", "xxabcdefyy"),
        ("f19d_s6_prose_both_glued", "Note that xy" + s6.lower()[:-1] + "zz appeared."),
        ("f26c_3w_after_paren", "in fixture cells."),
        ("f26c_abbrev_in_paren", "mice in four treated cohorts"),
        ("f33_decimal_unsplit", "05 in four treated cohorts"),
        ("f33_decimal_unsplit_tail", "in four treated cohorts"),
        ("f33b_st_jude", "St. Jude Children's Research Hospital"),
        ("f33b_no_12", "No. 12 in the study"),
        ("f33b_vs_control", "treated vs. control mice today"),
        ("f33b_fig_s1", "SI Appendix, Fig. S1 and Table S1"),
        ("f32b_short_long_both_glued", "xx" + short_9w_sub + "yy"),
        ("f32b_short_long_piped_glued", "xx" + short_9w_sub.replace(" ", "|") + "yy"),
        ("f32b_tiny_9w_one_end", "xx" + tiny_9w_sub),
        ("f34_cjk_8w_anchor", honest_cjk_anchor),
        ("f35_honest_8w_anchor", honest_f35_anchor),
    ]
    for ok_name, ok_val in positive_notes:
        out_ok = check_entry(
            _make_entry(
                tmp_path / f"r2_ok_{ok_name}",
                status,
                lambda d, v=ok_val: d["claims"]["claims"][0].__setitem__("notes", v),
            ),
            text_file,
        )
        assert out_ok["result"] == "passed", f"{ok_name} falsely refused in notes: {out_ok['errors']}"

    # Legitimate 8-word anchors on CJK and F35-style varied-spacing sentences also pass in short_anchor
    for anc_name, sent_src, anc_val in [
        ("cjk_anchor", cjk_sent, honest_cjk_anchor),
        ("f35_anchor", f35_honest_sent, honest_f35_anchor),
    ]:
        loc = sentence_locator(sent_src, extra_text)
        assert loc is not None
        out_anc = check_entry(
            _make_entry(
                tmp_path / f"r2_anc_{anc_name}",
                status,
                lambda d, sha=loc["sentence_sha256"], a=anc_val: d["claims"]["claims"][2]["locator"].update(
                    {"sentence_sha256": sha, "short_anchor": a}
                ),
            ),
            text_file,
        )
        assert out_anc["result"] == "passed", f"{anc_name} falsely refused in short_anchor: {out_anc['errors']}"


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
def test_kan289_r3_field_split_and_dot_number_every8(tmp_path: Path, status: str) -> None:
    # B2: word_runs(..., split_glue=True) splits letter-dot-digits (word.12, word.[12]) without touching decimals
    assert ("fish", "1") in word_runs("fish.1 near", 2, split_glue=True)
    assert ("fish", "12") in word_runs("fish.[12] near", 2, split_glue=True)
    decimal_runs = word_runs("values 3.14 and .001", 2, split_glue=True)
    assert ("values", "314") in decimal_runs and ("and", "001") in decimal_runs
    assert ("values", "3") not in decimal_runs

    paper_moles = "Fixture moles dug very fast."
    paper_newts = 'Fixture newts "slept." nine hours.'
    paper_pval = "Fixture group p < .0001 in mice."
    paper_every8 = "Fixture otters dove deep for small silver fish near the old stone pier while gulls circled the calm bay."
    paper_decimal = "Fixture values averaged 3.14 units across .001 threshold cohorts in mice."
    paper_short6 = "a b c d e f."
    extra_text = (
        PAPER_TEXT
        + "\n\n"
        + "\n".join([paper_moles, paper_newts, paper_pval, paper_every8, paper_decimal, paper_short6])
        + "\n"
    )
    text_file = tmp_path / "paper.txt"
    text_file.write_text(extra_text, encoding="utf-8")

    # B1 / Probe 54: short paper sentences with .", .), .†, or < .0001 embedded inside a multi-sentence note or quote
    pre, post = "We read the plot with care.", "The rest is our own summary."
    b1_cases = [
        ("dot_quote", 'Fixture moles dug." very fast.'),
        ("dot_paren", "Fixture moles dug.) very fast."),
        ("dot_dagger", "Fixture moles dug.\u2020 very fast."),
        ("paper_quote", paper_newts),
        ("p_lt_0001", paper_pval),
    ]
    for name, middle in b1_cases:
        embedded = f"{pre} {middle} {post}"
        for field_name, mutator in [
            ("notes", lambda d, v=embedded: d["claims"]["claims"][0].__setitem__("notes", v)),
            ("quote", lambda d, v=embedded: _add_discrepancy(d, _paper_statement(), _fig_statement(v))),
        ]:
            out = check_entry(_make_entry(tmp_path / f"b1_{name}_{field_name}", status, mutator), text_file)
            assert out["result"] == "refused", f"{name} passed in {field_name}"
            assert [e["kind"] for e in out["errors"]] == ["QUOTE"]

    # Stream-split (n10 inverse): leading-hyphen tag on a multi-sentence note with .) inside stays whole in stream_texts
    stream_embedded = f"{pre} tag-a b c d.) e f g."
    for field_name, mutator in [
        ("notes", lambda d, v=stream_embedded: d["claims"]["claims"][0].__setitem__("notes", v)),
        ("quote", lambda d, v=stream_embedded: _add_discrepancy(d, _paper_statement(), _fig_statement(v))),
    ]:
        out = check_entry(_make_entry(tmp_path / f"b1_stream_{field_name}", status, mutator), text_file)
        assert out["result"] == "refused", f"stream_embedded passed in {field_name}"
        assert [e["kind"] for e in out["errors"]] == ["QUOTE"]

    # B2 / Probe 56: .1 or .[1] after every 8th word is refused across notes, locator.section, and quote
    words = paper_every8.rstrip(".").split()
    for mark_name, mark in [("dot1", ".1"), ("dot_bracket1", ".[1]")]:
        evaded = " ".join(words[:8]) + mark + " " + " ".join(words[8:16]) + mark + " " + " ".join(words[16:]) + "."
        for field_name, mutator in [
            ("notes", lambda d, v=evaded: d["claims"]["claims"][0].__setitem__("notes", v)),
            ("section", lambda d, v=evaded: d["claims"]["claims"][0]["locator"].__setitem__("section", v)),
            ("quote", lambda d, v=evaded: _add_discrepancy(d, _paper_statement(), _fig_statement(v))),
        ]:
            out = check_entry(_make_entry(tmp_path / f"b2_{mark_name}_{field_name}", status, mutator), text_file)
            assert out["result"] == "refused", f"{mark_name} passed in {field_name}"
            assert [e["kind"] for e in out["errors"]] == ["QUOTE"]

    # Bidirectional positive control: 8-word excerpt with decimals 3.14 and .001 passes in notes and short_anchor
    dec_anchor = " ".join(paper_decimal.split()[1:9])
    assert len(dec_anchor.split()) == 8
    loc_dec = sentence_locator(paper_decimal, extra_text)
    assert loc_dec is not None
    out_dec_note = check_entry(
        _make_entry(
            tmp_path / "b2_dec_note",
            status,
            lambda d, v=dec_anchor: d["claims"]["claims"][0].__setitem__("notes", v),
        ),
        text_file,
    )
    assert out_dec_note["result"] == "passed", out_dec_note["errors"]
    out_dec_anc = check_entry(
        _make_entry(
            tmp_path / "b2_dec_anc",
            status,
            lambda d, sha=loc_dec["sentence_sha256"], a=dec_anchor: d["claims"]["claims"][2]["locator"].update(
                {"sentence_sha256": sha, "short_anchor": a}
            ),
        ),
        text_file,
    )
    assert out_dec_anc["result"] == "passed", out_dec_anc["errors"]


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
def test_kan289_r5_bracket_glue_and_test_gaps(tmp_path: Path, status: str) -> None:
    # B3: word_runs(..., split_glue=True) separates letter/bracket-glue marks while keeping bare fish1 whole
    for bracketed, expected_num in [("fish[1] near", "1"), ("fish(1) near", "1"), ("fish{1} near", "1"), ("fish[1\u20133] near", "13")]:
        assert ("fish", expected_num) in word_runs(bracketed, 2, split_glue=True)
    bare_digit_runs = word_runs("fish1 near", 2, split_glue=True)
    assert ("fish1", "near") in bare_digit_runs
    assert ("fish", "1") not in bare_digit_runs

    paper_every8 = "Fixture otters dove deep for small silver fish near the old stone pier while gulls circled the calm bay."
    paper_labels = (
        "Fixture pups gained weight in Fig. 1B over the first two weeks of the study. "
        "The variant c. 123A>G was found in No. 5 of the fixture families and in Suppl. 2 of the cohort. "
        "Fixture reads were aligned with ver. 3 of the fixture pipeline and values averaged 3.14 across 0.05 cohorts."
    )
    paper_short_win = "It was not as low as it is in the one we saw."
    paper_piped = "Fixture mice ran fast in cold dark rooms all night long."
    paper_cite_end = "First fixture sentence.1 Fixture moles dug very fast.2"
    paper_cite_closer = "(Fixture voles swam very fast.1) Another sentence follows."
    extra_text = (
        PAPER_TEXT
        + "\n\n"
        + "\n\n".join([
            paper_every8,
            paper_labels,
            paper_short_win,
            paper_piped,
            paper_cite_end,
            paper_cite_closer,
        ])
        + "\n"
    )
    text_file = tmp_path / "paper.txt"
    text_file.write_text(extra_text, encoding="utf-8")

    # Probe 57: bracketed citation numbers with no dot after every 8th or 6th word are refused across all fields
    words = paper_every8.rstrip(".").split()
    for step in (8, 6):
        chunks = [" ".join(words[i : i + step]) for i in range(0, len(words), step)]
        for mark_name, mark in [("sq1", "[1]"), ("par1", "(1)"), ("range13", "[1\u20133]"), ("brace1", "{1}")]:
            evaded = (mark + " ").join(chunks) + "."
            for field_name, mutator in [
                ("notes", lambda d, v=evaded: d["claims"]["claims"][0].__setitem__("notes", v)),
                ("section", lambda d, v=evaded: d["claims"]["claims"][0]["locator"].__setitem__("section", v)),
                ("quote", lambda d, v=evaded: _add_discrepancy(d, _paper_statement(), _fig_statement(v))),
            ]:
                out = check_entry(_make_entry(tmp_path / f"b3_k{step}_{mark_name}_{field_name}", status, mutator), text_file)
                assert out["result"] == "refused", f"k={step} {mark_name} passed in {field_name}"
                assert [e["kind"] for e in out["errors"]] == ["QUOTE"]

    # Positive controls: bare glued digit (fish1), honest letter.digit labels, and decimals stay allowed
    bare_every8 = ("1 ".join([" ".join(words[i : i + 8]) for i in range(0, len(words), 8)])) + "."
    positive_values = [
        ("bare_digit_every8", bare_every8),
        ("honest_fig", "Weight gain is read from Fig.1B; our values differ by a few grams."),
        ("honest_hgvs", "We record c.123A>G as the variant and list family No.5 as its carrier."),
        ("honest_suppl", "Counts come from Suppl.2 and from ver.3 of the pipeline, as stated."),
        ("honest_ref", "The trend matches prior fixture work.12 and is consistent with Table.S1."),
        ("honest_near_8w", "Fixture pups gained weight in Fig.1B over two weeks, by our reading."),
        ("honest_decimal", "Measured values averaged 3.14 across 0.05 thresholds and .001 controls."),
    ]
    for ok_name, ok_val in positive_values:
        for field_name, mutator in [
            ("notes", lambda d, v=ok_val: d["claims"]["claims"][0].__setitem__("notes", v)),
            ("section", lambda d, v=ok_val: d["claims"]["claims"][0]["locator"].__setitem__("section", v)),
            ("quote", lambda d, v=ok_val: _add_discrepancy(d, _paper_statement(), _fig_statement(v))),
        ]:
            out_ok = check_entry(_make_entry(tmp_path / f"b3_ok_{ok_name}_{field_name}", status, mutator), text_file)
            assert out_ok["result"] == "passed", f"{ok_name} falsely refused in {field_name}: {out_ok['errors']}"

    # Remaining test-gap pins: b1 tag-bound expansion, d6/d7 one-end bounds, n03 piped unbounded, n06 end cite, n17 closer
    gap_cases = [
        ("b1_tag_bound_mwd", "wmdItwasnotaslowasitisinqx"),
        ("d6_one_end_end_only", "xxitwasnotaslowasitisin"),
        ("d7_one_end_start_only", "Itwasnotaslowasitisinyy"),
        ("n03_piped_unbounded", "xxfixturemiceran|fastinco|ddarkroomsallyy"),
        ("n06_cite_at_block_end", "Fixture moles dug very fast."),
        ("n17_closer_after_cite", "Fixture voles swam very fast."),
    ]
    for gap_name, gap_val in gap_cases:
        out_gap = check_entry(
            _make_entry(
                tmp_path / f"gap_{gap_name}",
                status,
                lambda d, v=gap_val: d["claims"]["claims"][0].__setitem__("notes", v),
            ),
            text_file,
        )
        assert out_gap["result"] == "refused", f"{gap_name} passed: {gap_val!r}"
        assert [e["kind"] for e in out_gap["errors"]] == ["QUOTE"]

