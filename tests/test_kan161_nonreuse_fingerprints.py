"""KAN-161: fingerprints (sentence_sha256 + short_anchor) for models_disease and discrepancy statements on non-reuse papers."""

from __future__ import annotations

import io
from pathlib import Path
import shutil
import sys
from typing import Any, Callable

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import cli, paper_text, site  # noqa: E402
from a4b.grounding import MAX_ANCHOR_WORDS, sentence_locator, sentence_sha256  # noqa: E402
from a4b.paper_check_v02 import check_entry  # noqa: E402
from a4b.schema_v02 import validate_entry, validate_entry_docs  # noqa: E402

VALID = REPO_ROOT / "tests" / "fixtures" / "kan152" / "valid_entry"
PAPER_TEXT = (REPO_ROOT / "tests" / "fixtures" / "kan155" / "paper.txt").read_text(encoding="utf-8")
PMCID = "PMC0000001"
SENTENCES = {
    "K152.c01": "FAKE_GENE_1 RNA was higher in fixture disease A donors than in fixture healthy donors.",
    "K152.c02": "FAKE_GENE_1 and FAKE_GENE_2 levels rose together across fixture donors.",
    "K152.c04": "Fixture sign A marked fixture disease A in every cohort.",
    "K152.c05": "Higher FAKE_GENE_3 predicted fixture outcome B.",
}
DISEASE_SENTENCE = "Fixture cells serve as a model of fixture disease A."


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
    docs = {n: yaml.safe_load((folder / f"{n}.yaml").read_text(encoding="utf-8")) for n in ("paper", "experiments", "claims")}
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
        (folder / f"{name}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return folder


def _article(body_lines: list[str] | None = None) -> bytes:
    lines = body_lines if body_lines is not None else PAPER_TEXT.splitlines()[3:]
    body = "".join(f"<p>{line}</p>" for line in lines)
    return (
        f'<article><front><article-meta><article-id pub-id-type="pmcid">{PMCID}</article-id></article-meta></front>'
        f"<body><sec><title>Results</title>{body}</sec></body></article>"
    ).encode("utf-8")


def _locate_via_cli(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], sentence: str, *argv: str) -> dict[str, str]:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO((sentence + "\n").encode("utf-8")), encoding="utf-8"))
    code = cli.main(["sentence-locator", PMCID, *argv])
    out = capsys.readouterr()
    assert code == 0, out.err
    parsed = yaml.safe_load(out.out)
    assert sorted(parsed) == ["sentence_sha256", "short_anchor"]
    return parsed


def _add_model(docs: dict[str, Any], md_entry: dict[str, Any]) -> None:
    docs["experiments"]["models"] = [{
        "model_id": "m_fixture",
        "taxon": "NCBITaxon:9606",
        "perturbations": [],
        "delivery": {"mode": "in_culture"},
        "models_disease": [md_entry],
    }]


def _add_discrepancy(docs: dict[str, Any], st0: dict[str, Any], st1: dict[str, Any], kind: str = "within_paper") -> None:
    docs["claims"]["discrepancies"] = [{
        "discrepancy_id": "d01",
        "kind": kind,
        "statements": [st0, st1],
        "claim_ids": ["K152.c01"],
    }]


# --- Non-reuse passes with fingerprints in models_disease and discrepancies ---


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
def test_nonreuse_fingerprints_pass_schema_and_check_entry(tmp_path: Path, status: str) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")
    md_loc = sentence_locator(DISEASE_SENTENCE, PAPER_TEXT)
    st0_loc = sentence_locator(SENTENCES["K152.c04"], PAPER_TEXT)
    st1_loc = sentence_locator(SENTENCES["K152.c05"], PAPER_TEXT)
    assert md_loc and st0_loc and st1_loc

    def edit(docs: dict[str, Any]) -> None:
        _add_model(docs, {"disease": {"kind": "disease", "label": "fixture disease A"}, **md_loc})
        _add_discrepancy(
            docs,
            {**st0_loc, "locator": {"section": "Results"}},
            {**st1_loc, "locator": {"section": "Results"}},
        )

    entry = _make_entry(tmp_path, status, edit)
    assert validate_entry(entry, skip_registry=True) == []
    assert "quote" not in (entry / "experiments.yaml").read_text(encoding="utf-8")
    assert "quote" not in (entry / "claims.yaml").read_text(encoding="utf-8")
    out = check_entry(entry, text_file)
    assert out["result"] == "passed", out["errors"]


def test_nonreuse_passes_via_cli_sentence_locator_and_fetched_xml(monkeypatch, capsys, tmp_path) -> None:
    # Include unicode dashes, smart quotes, and line-wrapped whitespace to verify exact normalization sha parity.
    raw_disease_xml = "Fixture cells\u2014engineered in vitro\u2014serve as a \u201cmodel\u201d of fixture disease A."
    raw_disc_0 = "FAKE_GENE_1 \u2013 level rose in fixture cohort X."
    raw_disc_1 = "FAKE_GENE_1 did not change in fixture cohort Y."
    extra_lines = [raw_disease_xml, raw_disc_0, raw_disc_1]
    monkeypatch.setattr(paper_text, "_http_get", lambda url: _article(PAPER_TEXT.splitlines()[3:] + extra_lines))

    md_loc = _locate_via_cli(monkeypatch, capsys, "Fixture cells-engineered in vitro-serve as a \"model\" of fixture disease A.")
    st0_loc = _locate_via_cli(monkeypatch, capsys, "FAKE_GENE_1 - level rose in fixture cohort X.")
    st1_loc = _locate_via_cli(monkeypatch, capsys, raw_disc_1)

    def edit(docs: dict[str, Any]) -> None:
        _add_model(docs, {"disease": {"kind": "disease", "label": "fixture disease A"}, **md_loc})
        _add_discrepancy(
            docs,
            {**st0_loc, "locator": {"section": "Results"}},
            {**st1_loc, "locator": {"section": "Results"}},
        )

    entry = _make_entry(tmp_path, "free_to_read_no_reuse", edit)
    assert cli.main(["check-paper", str(entry)]) == 0
    out_text = capsys.readouterr().out
    assert out_text.splitlines()[-1].startswith("RESULT: passed (text from fetched, europepmc")


def test_nonreuse_paper_vs_repository_and_read_from_figure_discrepancies(tmp_path: Path) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")
    st0_loc = sentence_locator(SENTENCES["K152.c04"], PAPER_TEXT)
    assert st0_loc

    # paper_vs_repository: paper statement uses fingerprint, repository statement keeps quote
    def edit_repo(docs: dict[str, Any]) -> None:
        _add_discrepancy(
            docs,
            {**st0_loc, "locator": {"section": "Results"}},
            {"quote": "fixture record states absent", "repository": "GEO", "accession": "GSE000000", "field": "diagnosis"},
            kind="paper_vs_repository",
        )

    assert check_entry(_make_entry(tmp_path / "repo", "free_to_read_no_reuse", edit_repo), text_file)["result"] == "passed"

    # within_paper with one fingerprint text statement and one read_from_figure statement in contributor's words
    def edit_fig(docs: dict[str, Any]) -> None:
        _add_discrepancy(
            docs,
            {**st0_loc, "locator": {"section": "Results"}},
            {"quote": "bars show lower signal in cases", "locator": {"section": "Results", "figure_or_table": "Figure 1B"}, "read_from_figure": True},
        )

    out = check_entry(_make_entry(tmp_path / "fig", "free_to_read_no_reuse", edit_fig), text_file)
    assert out["result"] == "passed" and out["statements_read_from_figure"] == 1


# --- Non-reuse fails loudly on verbatim quotes, bad hashes, bad anchors, or combined leaks ---


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
def test_nonreuse_refuses_quote_in_models_disease_or_either_discrepancy_statement(tmp_path: Path, status: str) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")
    st_loc = sentence_locator(SENTENCES["K152.c04"], PAPER_TEXT)
    assert st_loc

    # 1. models_disease with quote
    def edit_md(docs: dict[str, Any]) -> None:
        _add_model(docs, {"disease": {"kind": "disease", "label": "fixture disease A"}, "quote": DISEASE_SENTENCE})

    out_md = check_entry(_make_entry(tmp_path / "md", status, edit_md), text_file)
    assert out_md["result"] == "refused"
    assert [e["kind"] for e in out_md["errors"]] == ["QUOTE"]
    assert "models_disease must not hold a quote" in out_md["errors"][0]["message"]

    # 2. discrepancy statement 0 has quote while statement 1 is fingerprinted
    def edit_d0(docs: dict[str, Any]) -> None:
        _add_discrepancy(
            docs,
            {"quote": SENTENCES["K152.c05"], "locator": {"section": "Results"}},
            {**st_loc, "locator": {"section": "Results"}},
        )

    out_d0 = check_entry(_make_entry(tmp_path / "d0", status, edit_d0), text_file)
    assert out_d0["result"] == "refused"
    assert [e["kind"] for e in out_d0["errors"]] == ["QUOTE"]
    assert "statement from the paper's text must not hold a quote" in out_d0["errors"][0]["message"]

    # 3. discrepancy statement 1 has quote while statement 0 is fingerprinted
    def edit_d1(docs: dict[str, Any]) -> None:
        _add_discrepancy(
            docs,
            {**st_loc, "locator": {"section": "Results"}},
            {"quote": SENTENCES["K152.c05"], "locator": {"section": "Results"}},
        )

    out_d1 = check_entry(_make_entry(tmp_path / "d1", status, edit_d1), text_file)
    assert out_d1["result"] == "refused"
    assert [e["kind"] for e in out_d1["errors"]] == ["QUOTE"]
    assert "statement from the paper's text must not hold a quote" in out_d1["errors"][0]["message"]

    # 4. paper_vs_repository with quote on the paper statement
    def edit_pvr(docs: dict[str, Any]) -> None:
        _add_discrepancy(
            docs,
            {"quote": SENTENCES["K152.c04"], "locator": {"section": "Results"}},
            {"quote": "fixture record states absent", "repository": "GEO", "accession": "GSE000000", "field": "diagnosis"},
            kind="paper_vs_repository",
        )

    out_pvr = check_entry(_make_entry(tmp_path / "pvr", status, edit_pvr), text_file)
    assert out_pvr["result"] == "refused"
    assert [e["kind"] for e in out_pvr["errors"]] == ["QUOTE"]
    assert "statement from the paper's text must not hold a quote" in out_pvr["errors"][0]["message"]

    # 5. Also refused without text (--no-fetch)
    out_nofetch = check_entry(_make_entry(tmp_path / "nofetch", status, edit_d1), fetch=False)
    assert out_nofetch["result"] == "refused" and out_nofetch["errors"][0]["kind"] == "QUOTE"


def test_nonreuse_refuses_quote_even_alongside_fingerprint(tmp_path: Path) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")
    md_loc = sentence_locator(DISEASE_SENTENCE, PAPER_TEXT)
    st_loc = sentence_locator(SENTENCES["K152.c04"], PAPER_TEXT)
    assert md_loc and st_loc

    def edit(docs: dict[str, Any]) -> None:
        _add_model(docs, {"disease": {"kind": "disease", "label": "fixture disease A"}, "quote": DISEASE_SENTENCE, **md_loc})
        _add_discrepancy(
            docs,
            {"quote": SENTENCES["K152.c04"], **st_loc, "locator": {"section": "Results"}},
            {**sentence_locator(SENTENCES["K152.c05"], PAPER_TEXT), "locator": {"section": "Results"}},  # type: ignore[arg-type]
        )

    out = check_entry(_make_entry(tmp_path, "free_to_read_no_reuse", edit), text_file)
    assert out["result"] == "refused"
    assert len(out["errors"]) == 2
    assert all(e["kind"] == "QUOTE" and "must not hold a quote" in e["message"] for e in out["errors"])


def test_anchor_length_validation_on_models_disease_and_discrepancies(tmp_path: Path) -> None:
    long_sentence = "Alpha beta gamma delta epsilon zeta eta theta iota kappa lambda."
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT + f"\n{long_sentence}\n", encoding="utf-8")
    sha = sentence_sha256(long_sentence)
    words = long_sentence.split()
    eight = " ".join(words[:MAX_ANCHOR_WORDS])
    nine = " ".join(words[: MAX_ANCHOR_WORDS + 1])

    def make_cases(anchor: str) -> tuple[dict[str, Any], dict[str, Any]]:
        md = {"disease": {"kind": "disease", "label": "fixture disease A"}, "sentence_sha256": sha, "short_anchor": anchor}
        st = {"sentence_sha256": sha, "short_anchor": anchor, "locator": {"section": "Results"}}
        return md, st

    md_8, st_8 = make_cases(eight)
    st_other = {**sentence_locator(SENTENCES["K152.c05"], PAPER_TEXT), "locator": {"section": "Results"}}  # type: ignore[arg-type]

    def edit_ok(docs: dict[str, Any]) -> None:
        _add_model(docs, md_8)
        _add_discrepancy(docs, st_8, st_other)

    assert check_entry(_make_entry(tmp_path / "eight", "free_to_read_no_reuse", edit_ok), text_file)["result"] == "passed"

    md_9, st_9 = make_cases(nine)

    def edit_bad_md(docs: dict[str, Any]) -> None:
        _add_model(docs, md_9)

    out_md = check_entry(_make_entry(tmp_path / "nine_md", "free_to_read_no_reuse", edit_bad_md), text_file)
    assert out_md["result"] == "refused"
    assert f"short_anchor holds at most {MAX_ANCHOR_WORDS} words" in out_md["errors"][0]["message"]

    def edit_bad_disc(docs: dict[str, Any]) -> None:
        _add_discrepancy(docs, st_9, st_other)

    out_disc = check_entry(_make_entry(tmp_path / "nine_disc", "free_to_read_no_reuse", edit_bad_disc), text_file)
    assert out_disc["result"] == "refused"
    assert f"short_anchor holds at most {MAX_ANCHOR_WORDS} words" in out_disc["errors"][0]["message"]


def test_schema_refuses_malformed_fingerprint_models_disease_and_discrepancies(tmp_path: Path) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")
    md_loc = sentence_locator(DISEASE_SENTENCE, PAPER_TEXT)
    st_loc = sentence_locator(SENTENCES["K152.c04"], PAPER_TEXT)
    assert md_loc and st_loc

    # Missing short_anchor when sentence_sha256 is present
    def md_no_anchor(docs: dict[str, Any]) -> None:
        _add_model(docs, {"disease": {"kind": "disease", "label": "fixture disease A"}, "sentence_sha256": md_loc["sentence_sha256"]})

    out = check_entry(_make_entry(tmp_path / "md_no_anchor", "free_to_read_no_reuse", md_no_anchor), text_file)
    assert out["result"] == "refused" and out["errors"][0]["kind"] == "FORMAT"

    def disc_no_anchor(docs: dict[str, Any]) -> None:
        _add_discrepancy(
            docs,
            {"sentence_sha256": st_loc["sentence_sha256"], "locator": {"section": "Results"}},
            {**sentence_locator(SENTENCES["K152.c05"], PAPER_TEXT), "locator": {"section": "Results"}},  # type: ignore[arg-type]
        )

    out2 = check_entry(_make_entry(tmp_path / "disc_no_anchor", "free_to_read_no_reuse", disc_no_anchor), text_file)
    assert out2["result"] == "refused" and out2["errors"][0]["kind"] == "FORMAT"

    # read_from_figure: true cannot carry sentence_sha256 or short_anchor
    def fig_with_sha(docs: dict[str, Any]) -> None:
        _add_discrepancy(
            docs,
            {**st_loc, "locator": {"section": "Results"}},
            {
                "quote": "bars higher in cases",
                "sentence_sha256": st_loc["sentence_sha256"],
                "locator": {"section": "Results", "figure_or_table": "Figure 1"},
                "read_from_figure": True,
            },
        )

    out3 = check_entry(_make_entry(tmp_path / "fig_with_sha", "free_to_read_no_reuse", fig_with_sha), text_file)
    assert out3["result"] == "refused" and out3["errors"][0]["kind"] == "FORMAT"
    assert "read from a figure is described in quote" in out3["errors"][0]["message"]


def test_empty_sha_wrong_sha_wrong_anchor_and_shared_anchor_checks(tmp_path: Path) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")
    md_loc = sentence_locator(DISEASE_SENTENCE, PAPER_TEXT)
    st_loc = sentence_locator(SENTENCES["K152.c04"], PAPER_TEXT)
    st2_loc = sentence_locator(SENTENCES["K152.c05"], PAPER_TEXT)
    assert md_loc and st_loc and st2_loc

    # Empty-sentence sha refused
    def empty_sha(docs: dict[str, Any]) -> None:
        _add_model(docs, {"disease": {"kind": "disease", "label": "fixture disease A"}, "sentence_sha256": sentence_sha256(""), "short_anchor": "x"})

    out_empty = check_entry(_make_entry(tmp_path / "empty_sha", "free_to_read_no_reuse", empty_sha), text_file)
    assert out_empty["result"] == "refused" and "fingerprint of an empty sentence" in out_empty["errors"][0]["message"]

    # Wrong sha (not in paper) fails grounding
    def bad_sha(docs: dict[str, Any]) -> None:
        _add_model(docs, {"disease": {"kind": "disease", "label": "fixture disease A"}, "sentence_sha256": sentence_sha256("Not in paper."), "short_anchor": "Not in paper"})
        _add_discrepancy(
            docs,
            {"sentence_sha256": sentence_sha256("Also not in paper."), "short_anchor": "Also not", "locator": {"section": "Results"}},
            {**st2_loc, "locator": {"section": "Results"}},
        )

    out_bad_sha = check_entry(_make_entry(tmp_path / "bad_sha", "free_to_read_no_reuse", bad_sha), text_file)
    assert out_bad_sha["result"] == "refused" and len(out_bad_sha["errors"]) == 2
    assert all("no sentence in the paper matches" in e["message"] for e in out_bad_sha["errors"])

    # Valid sha + anchor not in that sentence fails grounding
    def bad_anchor(docs: dict[str, Any]) -> None:
        _add_model(docs, {"disease": {"kind": "disease", "label": "fixture disease A"}, "sentence_sha256": md_loc["sentence_sha256"], "short_anchor": "FAKE_GENE_3 predicted"})

    out_bad_anchor = check_entry(_make_entry(tmp_path / "bad_anchor", "free_to_read_no_reuse", bad_anchor), text_file)
    assert out_bad_anchor["result"] == "refused" and "no sentence in the paper matches" in out_bad_anchor["errors"][0]["message"]

    # Sharing a sentence_sha256 across claim and models_disease (or discrepancy) with different short_anchors is refused
    def split_anchor(docs: dict[str, Any]) -> None:
        _add_model(
            docs,
            {
                "disease": {"kind": "disease", "label": "fixture disease A"},
                "sentence_sha256": st_loc["sentence_sha256"],
                "short_anchor": "in every cohort.",
            },
        )

    out_split = check_entry(_make_entry(tmp_path / "split_anchor", "free_to_read_no_reuse", split_anchor), text_file)
    assert out_split["result"] == "refused" and "share one short_anchor" in out_split["errors"][0]["message"]


def test_combined_anchors_across_claims_models_and_discrepancies_cannot_reconstruct_nine_words(tmp_path: Path) -> None:
    s1 = "FAKE_GENE_10 alpha beta gamma delta epsilon zeta eta."
    s2 = "FAKE_GENE_10 alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu."
    text_file = tmp_path / "paper.txt"
    text_file.write_text(f"## Results\n{s1} {s2}\n" + PAPER_TEXT, encoding="utf-8")
    words = s2[:-1].split()
    loc1 = sentence_locator(s1, text_file.read_text(encoding="utf-8"))
    loc2 = sentence_locator(s2, text_file.read_text(encoding="utf-8"))
    assert loc1 and loc2

    def leak_across_sections(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][0]["locator"].update(sentence_sha256=loc1["sentence_sha256"], short_anchor=" ".join(words[:7]))
        _add_model(docs, {"disease": {"kind": "disease", "label": "fixture disease A"}, "sentence_sha256": loc2["sentence_sha256"], "short_anchor": " ".join(words[7:])})

    out = check_entry(_make_entry(tmp_path, "free_to_read_no_reuse", leak_across_sections), text_file)
    assert out["result"] == "refused"
    assert "combined short_anchor values cannot cover 9 or more consecutive words" in out["errors"][0]["message"]


# --- CC0 and CC BY entries keep verbatim quotes without regression ---


@pytest.mark.parametrize("licence", ["CC-BY-4.0", "CC0-1.0"])
def test_open_access_cc0_and_cc_by_keep_quotes_and_permit_export_quotes(tmp_path: Path, licence: str) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")

    def edit(docs: dict[str, Any]) -> None:
        docs["paper"]["license"] = licence
        _add_model(docs, {"disease": {"kind": "disease", "label": "fixture disease A"}, "quote": DISEASE_SENTENCE})
        _add_discrepancy(
            docs,
            {"quote": SENTENCES["K152.c04"], "locator": {"section": "Results"}},
            {"quote": SENTENCES["K152.c05"], "locator": {"section": "Results"}},
        )

    entry = _make_entry(tmp_path, "open_access_reuse", edit)
    assert validate_entry(entry, skip_registry=True) == []
    assert check_entry(entry, text_file)["result"] == "passed"
    assert site.quote_permitted(licence, "open_access_reuse") is True


def test_pooled_check_catches_anchor_plus_note_and_short_anchors_under_five_words(tmp_path: Path) -> None:
    s_tail = "Fixture donors in cohort C showed lower FAKE_GENE_5 than matched controls from region D overall."
    s_four = "FAKE_GENE_4 stayed flat."
    s_head = "Treated fixture mice from batch E displayed higher FAKE_GENE_6 across seven separate tissue samples."
    text_file = tmp_path / "paper.txt"
    text_file.write_text(f"## Results\n{s_tail} {s_four} {s_head}\n" + PAPER_TEXT, encoding="utf-8")
    tail_words = s_tail[:-1].split()
    head_words = s_head.split()

    # 1. models_disease anchor + claim note = 16-word sentence
    def anchor_plus_note(docs: dict[str, Any]) -> None:
        _add_model(
            docs,
            {
                "disease": {"kind": "disease", "label": "fixture disease A"},
                "sentence_sha256": sentence_sha256(s_tail),
                "short_anchor": " ".join(tail_words[:8]),
            },
        )
        docs["claims"]["claims"][0]["notes"] = " ".join(tail_words[8:])

    out_note = check_entry(_make_entry(tmp_path / "note", "free_to_read_no_reuse", anchor_plus_note), text_file)
    assert out_note["result"] == "refused"
    msg_note = out_note["errors"][0]["message"]
    assert msg_note.startswith("claims.yaml, experiments.yaml:")
    assert "write this in your own words" not in msg_note

    # 2. 8 + 3 + 8 words across models_disease anchors = 19 consecutive words; prefix names experiments.yaml
    def models_eight_three_eight(docs: dict[str, Any]) -> None:
        docs["experiments"]["models"] = [{
            "model_id": "m_fixture",
            "taxon": "NCBITaxon:9606",
            "perturbations": [],
            "delivery": {"mode": "in_culture"},
            "models_disease": [
                {
                    "disease": {"kind": "disease", "label": "fixture disease A"},
                    "sentence_sha256": sentence_sha256(s_tail),
                    "short_anchor": " ".join(s_tail.split()[-8:]),
                },
                {
                    "disease": {"kind": "disease", "label": "fixture disease A"},
                    "sentence_sha256": sentence_sha256(s_four),
                    "short_anchor": s_four,
                },
                {
                    "disease": {"kind": "disease", "label": "fixture disease A"},
                    "sentence_sha256": sentence_sha256(s_head),
                    "short_anchor": " ".join(head_words[:8]),
                },
            ],
        }]

    out_md = check_entry(_make_entry(tmp_path / "md_838", "free_to_read_no_reuse", models_eight_three_eight), text_file)
    assert out_md["result"] == "refused"
    msg_md = out_md["errors"][0]["message"]
    assert msg_md.startswith("experiments.yaml:")
    assert "combined short_anchor values cannot cover 9 or more consecutive words" in msg_md
    assert "write this in your own words" not in msg_md

    # 3. <5-word discrepancy anchor bridges two 8-word anchors (kills m17_anchor_path_drops_discrepancies)
    def disc_bridges_838(docs: dict[str, Any]) -> None:
        docs["experiments"]["models"] = [{
            "model_id": "m_fixture",
            "taxon": "NCBITaxon:9606",
            "perturbations": [],
            "delivery": {"mode": "in_culture"},
            "models_disease": [
                {
                    "disease": {"kind": "disease", "label": "fixture disease A"},
                    "sentence_sha256": sentence_sha256(s_tail),
                    "short_anchor": " ".join(s_tail.split()[-8:]),
                },
                {
                    "disease": {"kind": "disease", "label": "fixture disease A"},
                    "sentence_sha256": sentence_sha256(s_head),
                    "short_anchor": " ".join(head_words[:8]),
                },
            ],
        }]
        _add_discrepancy(
            docs,
            {"sentence_sha256": sentence_sha256(s_four), "short_anchor": s_four, "locator": {"section": "Results"}},
            {**sentence_locator(SENTENCES["K152.c05"], PAPER_TEXT), "locator": {"section": "Results"}},  # type: ignore[arg-type]
        )

    out_disc = check_entry(_make_entry(tmp_path / "disc_838", "free_to_read_no_reuse", disc_bridges_838), text_file)
    assert out_disc["result"] == "refused"
    assert "combined short_anchor values cannot cover 9 or more consecutive words" in out_disc["errors"][0]["message"]


def test_honest_adjacent_sentence_locator_fingerprints_pass(tmp_path: Path) -> None:
    sent_a = "FAKE_GENE_8 rose in fixture cases."
    sent_b = "FAKE_GENE_8 fell in fixture cases from the second cohort."
    sent_c = "FAKE_GENE_9 stayed unchanged."
    sent_d = "FAKE_GENE_10 also stayed flat."
    sent_e = "FAKE_GENE_11 remained completely flat."
    text = PAPER_TEXT + f"\n{sent_a} {sent_b}\n\n{sent_c} {sent_d} {sent_e}\n"
    text_file = tmp_path / "paper.txt"
    text_file.write_text(text, encoding="utf-8")
    la = sentence_locator(sent_a, text)
    lb = sentence_locator(sent_b, text)
    lc = sentence_locator(sent_c, text)
    ld = sentence_locator(sent_d, text)
    le = sentence_locator(sent_e, text)
    assert la and lb and lc and ld and le

    # Honest adjacent discrepancy statements pass
    def adjacent_disc(docs: dict[str, Any]) -> None:
        _add_discrepancy(docs, {**la, "locator": {"section": "Results"}}, {**lb, "locator": {"section": "Results"}})

    assert check_entry(_make_entry(tmp_path / "adj_disc", "free_to_read_no_reuse", adjacent_disc), text_file)["result"] == "passed"

    # Honest adjacent anchor + 5-word note on the second sentence covering >=9 consecutive tokens is refused
    def honest_plus_five_word_note(docs: dict[str, Any]) -> None:
        _add_discrepancy(docs, {**la, "locator": {"section": "Results"}}, {**lb, "locator": {"section": "Results"}})
        docs["claims"]["claims"][0]["notes"] = "cases from the second cohort"

    assert check_entry(_make_entry(tmp_path / "honest_note", "free_to_read_no_reuse", honest_plus_five_word_note), text_file)["result"] == "refused"

    # Three adjacent short sentences in a row (>=9 consecutive words) are refused
    def three_adjacent(docs: dict[str, Any]) -> None:
        _add_discrepancy(docs, {**lc, "locator": {"section": "Results"}}, {**ld, "locator": {"section": "Results"}})
        _add_model(docs, {"disease": {"kind": "disease", "label": "fixture disease A"}, **le})

    assert check_entry(_make_entry(tmp_path / "three_adj", "free_to_read_no_reuse", three_adjacent), text_file)["result"] == "refused"


def test_discrepancy_read_from_figure_false_empty_sha_and_shared_sha_mutants(tmp_path: Path) -> None:
    sentence = "Alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu."
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT + f"\n{sentence}\n", encoding="utf-8")
    st_loc = sentence_locator(SENTENCES["K152.c04"], PAPER_TEXT)
    assert st_loc

    # Kills m04: read_from_figure: false must still refuse quote
    def fig_false_with_quote(docs: dict[str, Any]) -> None:
        _add_discrepancy(
            docs,
            {"quote": SENTENCES["K152.c05"], "locator": {"section": "Results"}, "read_from_figure": False},
            {**st_loc, "locator": {"section": "Results"}},
        )

    out_m04 = check_entry(_make_entry(tmp_path / "m04", "free_to_read_no_reuse", fig_false_with_quote), text_file)
    assert out_m04["result"] == "refused" and [e["kind"] for e in out_m04["errors"]] == ["QUOTE"]

    # Kills m12: discrepancy anchor compared against claim anchors even when pooled words < 9
    sha = sentence_sha256(sentence)
    words = sentence[:-1].split()

    def shared_sha_short_gap(docs: dict[str, Any]) -> None:
        docs["claims"]["claims"][0]["locator"].update(sentence_sha256=sha, short_anchor=" ".join(words[:4]))
        _add_discrepancy(
            docs,
            {"sentence_sha256": sha, "short_anchor": " ".join(words[5:9]), "locator": {"section": "Results"}},
            {**st_loc, "locator": {"section": "Results"}},
        )

    out_m12 = check_entry(_make_entry(tmp_path / "m12", "free_to_read_no_reuse", shared_sha_short_gap), text_file)
    assert out_m12["result"] == "refused" and "share one short_anchor" in out_m12["errors"][0]["message"]

    # Kills m14: empty sentence sha on discrepancy refused even without paper text (fetch=False)
    def empty_sha_disc(docs: dict[str, Any]) -> None:
        _add_discrepancy(
            docs,
            {"sentence_sha256": sentence_sha256(""), "short_anchor": "x", "locator": {"section": "Results"}},
            {**st_loc, "locator": {"section": "Results"}},
        )

    out_m14 = check_entry(_make_entry(tmp_path / "m14", "free_to_read_no_reuse", empty_sha_disc), fetch=False)
    assert out_m14["result"] == "refused" and "fingerprint of an empty sentence" in out_m14["errors"][0]["message"]


def test_schema_refuses_missing_quote_and_extra_properties_on_models_and_discrepancies(tmp_path: Path) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")
    st_loc = sentence_locator(SENTENCES["K152.c04"], PAPER_TEXT)
    assert st_loc

    # Kills s01: models_disease without quote or fingerprint
    def md_no_quote(docs: dict[str, Any]) -> None:
        _add_model(docs, {"disease": {"kind": "disease", "label": "fixture disease A"}})

    entry_s01 = _make_entry(tmp_path / "s01", "open_access_reuse", md_no_quote)
    assert validate_entry(entry_s01, skip_registry=True) != []
    assert check_entry(entry_s01, text_file)["errors"][0]["kind"] == "FORMAT"

    # Kills s03: models_disease with extra unexpected key
    def md_extra_key(docs: dict[str, Any]) -> None:
        _add_model(docs, {"disease": {"kind": "disease", "label": "fixture disease A"}, **st_loc, "extra_key": "x"})

    entry_s03 = _make_entry(tmp_path / "s03", "free_to_read_no_reuse", md_extra_key)
    assert validate_entry(entry_s03, skip_registry=True) != []
    assert check_entry(entry_s03, text_file)["errors"][0]["kind"] == "FORMAT"

    # Kills s06: paper-text discrepancy statement without quote or fingerprint
    def stmt_no_quote(docs: dict[str, Any]) -> None:
        _add_discrepancy(
            docs,
            {"locator": {"section": "Results"}},
            {"quote": SENTENCES["K152.c05"], "locator": {"section": "Results"}},
        )

    entry_s06 = _make_entry(tmp_path / "s06", "open_access_reuse", stmt_no_quote)
    assert validate_entry(entry_s06, skip_registry=True) != []
    assert check_entry(entry_s06, text_file)["errors"][0]["kind"] == "FORMAT"

    # Kills s07: paper-text discrepancy statement with extra unexpected key
    def stmt_extra_key(docs: dict[str, Any]) -> None:
        _add_discrepancy(
            docs,
            {**st_loc, "locator": {"section": "Results"}, "extra_key": "x"},
            {**sentence_locator(SENTENCES["K152.c05"], PAPER_TEXT), "locator": {"section": "Results"}},  # type: ignore[arg-type]
        )

    entry_s07 = _make_entry(tmp_path / "s07", "free_to_read_no_reuse", stmt_extra_key)
    assert validate_entry(entry_s07, skip_registry=True) != []
    assert check_entry(entry_s07, text_file)["errors"][0]["kind"] == "FORMAT"

    # Kills s09: read_from_figure statement missing quote
    def fig_stmt_no_quote(docs: dict[str, Any]) -> None:
        _add_discrepancy(
            docs,
            {**st_loc, "locator": {"section": "Results"}},
            {"locator": {"section": "Results", "figure_or_table": "Figure 1B"}, "read_from_figure": True},
        )

    entry_s09 = _make_entry(tmp_path / "s09", "free_to_read_no_reuse", fig_stmt_no_quote)
    assert validate_entry(entry_s09, skip_registry=True) != []
    assert check_entry(entry_s09, text_file)["errors"][0]["kind"] == "FORMAT"


def test_exact_nine_word_streak_and_short_non_honest_anchor_mutants(tmp_path: Path) -> None:
    sentence = "Alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu."
    words = sentence[:-1].split()
    sha = sentence_sha256(sentence)
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT + f"\n{sentence}\n", encoding="utf-8")

    # Kills m43_streak_target_off_by_one: 5-word honest anchor + overlapping 5-word note = exact 9 words
    def exact_nine_words(docs: dict[str, Any]) -> None:
        _add_model(
            docs,
            {
                "disease": {"kind": "disease", "label": "fixture disease A"},
                "sentence_sha256": sha,
                "short_anchor": " ".join(words[:5]),
            },
        )
        docs["claims"]["claims"][0]["notes"] = " ".join(words[4:9])

    out_m43 = check_entry(_make_entry(tmp_path / "m43", "free_to_read_no_reuse", exact_nine_words), text_file)
    assert out_m43["result"] == "refused" and out_m43["errors"][0]["kind"] == "QUOTE"

    # Kills m41_short_non_honest_anchor_dropped: <5-word middle anchor + adjacent 5-word note = 9 words
    def short_non_honest_plus_note(docs: dict[str, Any]) -> None:
        _add_model(
            docs,
            {
                "disease": {"kind": "disease", "label": "fixture disease A"},
                "sentence_sha256": sha,
                "short_anchor": " ".join(words[2:6]),
            },
        )
        docs["claims"]["claims"][0]["notes"] = " ".join(words[6:11])

    out_m41 = check_entry(_make_entry(tmp_path / "m41", "free_to_read_no_reuse", short_non_honest_plus_note), text_file)
    assert out_m41["result"] == "refused" and out_m41["errors"][0]["kind"] == "QUOTE"
